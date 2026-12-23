#!/usr/bin/env python3

"""
Bridge a MySensors serial gateway to an MQTT broker.

Example MQTT topic:
  mysensors/4/0/V_LIGHT ON
"""

import argparse
import logging
import os
import signal
import sys
import threading
import time

import paho.mqtt.client as mqtt
import serial


V_CODES = [
    "TEMP", "HUM", "STATUS", "PERCENTAGE", "PRESSURE", "FORECAST", "RAIN",
    "RAINRATE", "WIND", "GUST", "DIRECTION", "UV", "WEIGHT", "DISTANCE",
    "IMPEDANCE", "ARMED", "TRIPPED", "WATT", "KWH", "SCENE_ON", "SCENE_OFF",
    "HVAC_FLOW_STATE", "HVAC_SPEED", "LIGHT_LEVEL", "VAR1", "VAR2", "VAR3",
    "VAR4", "VAR5", "UP", "DOWN", "STOP", "IR_SEND", "IR_RECEIVE", "FLOW",
    "VOLUME", "LOCK_STATUS", "LEVEL", "VOLTAGE", "CURRENT", "RGB", "RGBW",
    "ID", "UNIT_PREFIX", "HVAC_SETPOINT_COOL", "HVAC_SETPOINT_HEAT",
    "HVAC_FLOW_MODE", "TEXT", "CUSTOM", "POSITION", "IR_RECORD", "PH", "ORP",
    "EC", "VAR", "VA", "POWER_FACTOR",
]

I_CODES = [
    "BATTERY_LEVEL", "TIME", "VERSION", "ID_REQUEST", "ID_RESPONSE",
    "INCLUSION_MODE", "CONFIG", "FIND_PARENT", "FIND_PARENT_RESPONSE",
    "LOG_MESSAGE", "CHILDREN", "SKETCH_NAME", "SKETCH_VERSION", "REBOOT",
    "GATEWAY_READY", "SIGNING_PRESENTATION", "NONCE_REQUEST", "NONCE_RESPONSE",
    "HEARTBEAT_REQUEST", "PRESENTATION", "DISCOVER_REQUEST", "DISCOVER_RESPONSE",
    "HEARTBEAT_RESPONSE", "LOCKED", "PING", "PONG", "REGISTRATION_REQUEST",
    "REGISTRATION_RESPONSE", "DEBUG", "SIGNAL_REPORT_REQUEST",
    "SIGNAL_REPORT_REVERSE", "SIGNAL_REPORT_RESPONSE", "PRE_SLEEP_NOTIFICATION",
    "POST_SLEEP_NOTIFICATION",
]

S_CODES = [
    "DOOR", "MOTION", "SMOKE", "BINARY", "DIMMER", "COVER", "TEMP", "HUM",
    "BARO", "WIND", "RAIN", "UV", "WEIGHT", "POWER", "HEATER", "DISTANCE",
    "LIGHT_LEVEL", "ARDUINO_NODE", "ARDUINO_REPEATER_NODE", "LOCK", "IR",
    "WATER", "AIR_QUALITY", "CUSTOM", "DUST", "SCENE_CONTROLLER", "RGB_LIGHT",
    "RGBW_LIGHT", "COLOR_SENSOR", "HVAC", "MULTIMETER", "SPRINKLER",
    "WATER_LEAK", "SOUND", "VIBRATION", "MOISTURE", "INFO", "GAS", "GPS",
    "WATER_QUALITY",
]

V_INDEX = {name: index for index, name in enumerate(V_CODES)}
I_INDEX = {name: index for index, name in enumerate(I_CODES)}
V_ALIASES = {"LIGHT": "STATUS"}

STOP = threading.Event()
serial_lock = threading.Lock()
serial_port = None
mqtt_client = None


def parse_args():
    parser = argparse.ArgumentParser(description="MySensors MQTT/serial gateway")
    parser.add_argument(
        "--serial-port",
        default=os.getenv("MYSENSORS_SERIAL_PORT", "/dev/serial/by-id/"),
        help="Serial gateway device",
    )
    parser.add_argument(
        "--serial-bps",
        type=int,
        default=int(os.getenv("MYSENSORS_SERIAL_BPS", "115200")),
        help="Serial baud rate",
    )
    parser.add_argument(
        "--mqtt-host",
        default=os.getenv("MYSENSORS_MQTT_HOST", "192.168.1.166"),
        help="MQTT broker hostname",
    )
    parser.add_argument(
        "--mqtt-port",
        type=int,
        default=int(os.getenv("MYSENSORS_MQTT_PORT", "1883")),
        help="MQTT broker port",
    )
    parser.add_argument(
        "--mqtt-user",
        default=os.getenv("MYSENSORS_MQTT_USER"),
    )
    parser.add_argument(
        "--mqtt-password",
        default=os.getenv("MYSENSORS_MQTT_PASSWORD"),
    )
    parser.add_argument(
        "--topic-prefix",
        default=os.getenv("MYSENSORS_TOPIC_PREFIX", "topic"),
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("MYSENSORS_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args()


def valid_node_id(value):
    return 0 <= value <= 255


def mqtt_topic_from_serial(parts):
    if len(parts) < 6:
        raise ValueError("truncated MySensors serial frame")

    try:
        node_id = int(parts[0])
        child_id = int(parts[1])
        command = int(parts[2])
        subtype = int(parts[4])
    except ValueError as error:
        raise ValueError("non-numeric MySensors serial frame") from error

    if not valid_node_id(node_id) or not valid_node_id(child_id):
        raise ValueError("node or child ID outside 0-255")

    if command == 0:
        name = f"S_{S_CODES[subtype]}" if 0 <= subtype < len(S_CODES) else "S_UNKNOWN"
    elif command == 3:
        name = f"I_{I_CODES[subtype]}" if 0 <= subtype < len(I_CODES) else "I_UNKNOWN"
    else:
        name = f"V_{V_CODES[subtype]}" if 0 <= subtype < len(V_CODES) else "V_UNKNOWN"

    return f"{node_id}/{child_id}/{name}", ";".join(parts[5:])


def serial_frame_from_mqtt(topic, payload, topic_prefix):
    expected_prefix = f"{topic_prefix}/"
    if not topic.startswith(expected_prefix):
        raise ValueError("topic outside configured prefix")

    relative_topic = topic[len(expected_prefix):]
    parts = relative_topic.split("/")
    if len(parts) != 3:
        raise ValueError("topic must contain node_id/child_id/data_type")

    node_text, child_text, data_type = parts
    node_id = int(node_text)
    child_id = int(child_text)
    if not valid_node_id(node_id) or not valid_node_id(child_id):
        raise ValueError("node or child ID outside 0-255")

    data_type = data_type.upper()
    if data_type.startswith("I_"):
        command = "3"
        subtype_name = data_type[2:]
        subtype = I_INDEX.get(subtype_name)
        if subtype is None:
            raise ValueError(f"unknown internal data type: {data_type}")
    elif data_type.startswith("V_"):
        command = "1" if payload else "2"
        subtype_name = data_type[2:]
        subtype_name = V_ALIASES.get(subtype_name, subtype_name)
        subtype = V_INDEX.get(subtype_name)
        if subtype is None:
            raise ValueError(f"unknown variable data type: {data_type}")
    else:
        raise ValueError(f"unsupported data type: {data_type}")

    frame_payload = f";{payload}" if payload and command == "1" else ""
    if command == "3" and payload:
        frame_payload = f";{payload}"
    return f"{node_id};{child_id};{command};0;{subtype}{frame_payload}\n"


def open_serial(args):
    try:
        port = serial.Serial(
            args.serial_port,
            baudrate=args.serial_bps,
            timeout=1,
        )
        time.sleep(0.2)
        logging.info("Serial gateway connected on %s", args.serial_port)
        return port
    except serial.SerialException as error:
        logging.warning("Serial connection failed: %s", error)
        return None


def on_connect(client, userdata, flags, reason_code, properties=None):
    logging.info("MQTT connected (reason code %s)", reason_code)
    client.subscribe(f"{userdata.topic_prefix}/#", qos=1)
    client.publish(
        f"{userdata.topic_prefix}/gateway/status",
        "online",
        qos=1,
        retain=True,
    )


def on_disconnect(client, userdata, reason_code, properties=None):
    logging.warning("MQTT disconnected (reason code %s)", reason_code)


def on_mqtt_message(client, userdata, message):
    try:
        payload = message.payload.decode("utf-8").strip()
        frame = serial_frame_from_mqtt(
            message.topic,
            payload,
            userdata.topic_prefix,
        )
    except (UnicodeDecodeError, ValueError) as error:
        logging.warning("Ignoring MQTT message %s: %s", message.topic, error)
        return

    with serial_lock:
        if serial_port is None or not serial_port.is_open:
            logging.warning("Ignoring MQTT message because serial gateway is disconnected")
            return
        try:
            serial_port.write(frame.encode("ascii"))
            serial_port.flush()
            logging.debug("Serial out: %r", frame.rstrip())
        except serial.SerialException as error:
            logging.error("Serial write failed: %s", error)


class BridgeUserData:
    def __init__(self, topic_prefix):
        self.topic_prefix = topic_prefix


def create_mqtt_client(args):
    userdata = BridgeUserData(args.topic_prefix)

    try:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            userdata=userdata,
        )
    except AttributeError:
        client = mqtt.Client(userdata=userdata)

    client.enable_logger(logging.getLogger("paho"))
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_mqtt_message
    if args.mqtt_user:
        client.username_pw_set(args.mqtt_user, args.mqtt_password)

    client.will_set(
        f"{args.topic_prefix}/gateway/status",
        "offline",
        qos=1,
        retain=True,
    )
    return client


def shutdown(signum, frame):
    del signum, frame
    logging.info("Shutdown requested")
    STOP.set()


def main():
    global serial_port, mqtt_client

    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    signal.signal(signal.SIGINT, shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, shutdown)

    mqtt_client = create_mqtt_client(args)
    mqtt_client.connect_async(args.mqtt_host, args.mqtt_port)
    mqtt_client.loop_start()

    logging.info("MQTT mysensors serial gateway started")

    while not STOP.is_set():
        with serial_lock:
            if serial_port is None or not serial_port.is_open:
                serial_port = open_serial(args)

            port = serial_port

        if port is None:
            STOP.wait(2)
            continue

        try:
            raw_line = port.readline()
            if not raw_line:
                continue

            line = raw_line.decode("ascii", errors="ignore").strip()
            if not line:
                continue

            logging.debug("Serial in: %r", line)
            parts = line.split(";")
            relative_topic, payload = mqtt_topic_from_serial(parts)
            topic = f"{args.topic_prefix}/{relative_topic}"
            mqtt_client.publish(topic, payload, qos=1)
        except (serial.SerialException, OSError) as error:
            logging.error("Serial gateway disconnected: %s", error)
            with serial_lock:
                if serial_port is not None:
                    try:
                        serial_port.close()
                    except serial.SerialException:
                        pass
                serial_port = None
            STOP.wait(2)
        except (ValueError, IndexError) as error:
            logging.warning("Ignoring invalid serial frame %r: %s", line, error)

    if serial_port is not None:
        with serial_lock:
            try:
                serial_port.close()
            except serial.SerialException:
                pass
    mqtt_client.publish(
        f"{args.topic_prefix}/gateway/status",
        "offline",
        qos=1,
        retain=True,
    )
    mqtt_client.disconnect()
    mqtt_client.loop_stop()
    logging.info("Gateway stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
