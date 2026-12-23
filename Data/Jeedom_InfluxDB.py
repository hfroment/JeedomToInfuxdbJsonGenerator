#!/usr/bin/env python3

"""
Retrieve Jeedom HTTP GET requests and write values to InfluxDB.

Example:
  http://127.0.0.1:12345/updateData?name=Temperature&cmd_id=1048&val=21.5&location=Salon
"""

import argparse
import base64
import json
import logging
import math
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import parse, request
from urllib.error import HTTPError, URLError


DEFAULT_DEVICE_FILE = "jeedom devices to influxdb.json"


def parse_args():
    parser = argparse.ArgumentParser(description="Jeedom to InfluxDB HTTP bridge")
    parser.add_argument("--listen", default=os.getenv("JEEDOM_LISTEN_ADDRESS", ""))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("JEEDOM_LISTEN_PORT", "12345")),
    )
    parser.add_argument(
        "--devices",
        default=os.getenv("JEEDOM_DEVICES_FILE"),
        help="JSON device mapping",
    )
    parser.add_argument(
        "--influx-host",
        default=os.getenv("INFLUXDB_HOST", "192.168.1.166"),
    )
    parser.add_argument(
        "--influx-port",
        type=int,
        default=int(os.getenv("INFLUXDB_PORT", "8086")),
    )
    parser.add_argument(
        "--influx-database",
        default=os.getenv("INFLUXDB_DATABASE", "domoticz"),
    )
    parser.add_argument(
        "--influx-username",
        default=os.getenv("INFLUXDB_USERNAME"),
    )
    parser.add_argument(
        "--influx-password",
        default=os.getenv("INFLUXDB_PASSWORD"),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("INFLUXDB_TIMEOUT", "5")),
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=os.getenv("JEEDOM_LOG_LEVEL", "INFO"),
    )
    return parser.parse_args()


def escape_measurement(value):
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ")


def escape_tag(value):
    return str(value).replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ").replace("=", "\\=")


def escape_string(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


def format_field_value(value):
    text = str(value).strip()
    if not text:
        raise ValueError("value is empty")

    lowered = text.lower()
    if lowered in {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        raise ValueError("value must be a finite number")

    try:
        number = float(text)
        if not math.isfinite(number):
            raise ValueError("value must be a finite number")
        if number.is_integer():
            return str(int(number))
        return repr(number)
    except ValueError:
        lowered = text.lower()
        if lowered == "true":
            return "true"
        if lowered == "false":
            return "false"
        if lowered in {"on", "off"}:
            return "true" if lowered == "on" else "false"
        return f'"{escape_string(text)}"'


def load_devices(path):
    with path.open("r", encoding="utf-8") as device_file:
        devices = json.load(device_file)
    if not isinstance(devices, dict):
        raise ValueError("device mapping must be a JSON object")

    validated = {}
    for cmd_id, device in devices.items():
        if not isinstance(device, dict):
            continue
        data_type = device.get("DataType")
        idx = device.get("Idx")
        if data_type is not None and idx is not None:
            validated[str(cmd_id)] = {
                "DataType": str(data_type),
                "Idx": str(idx),
            }
    return validated


class JeedomInfluxBridge:
    def __init__(self, args, devices):
        self.args = args
        self.devices = devices

    def write(self, cmd_id, value):
        device = self.devices.get(str(cmd_id))
        if device is None:
            raise LookupError(f"cmd_id {cmd_id} is not in the device mapping")

        idx = device["Idx"]
        if not idx:
            raise ValueError(f"cmd_id {cmd_id} has no Idx")

        measurement = escape_measurement(device["DataType"])
        tag = escape_tag(idx)
        field_value = format_field_value(value)
        line = f"{measurement},idx={tag} value={field_value}"

        query = parse.urlencode({"db": self.args.influx_database})
        url = (
            f"http://{self.args.influx_host}:{self.args.influx_port}/write?"
            f"{query}"
        )
        headers = {"Content-Type": "application/octet-stream"}

        if self.args.influx_username:
            credentials = f"{self.args.influx_username}:{self.args.influx_password or ''}"
            encoded = base64.b64encode(credentials.encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {encoded}"

        http_request = request.Request(
            url,
            data=line.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with request.urlopen(http_request, timeout=self.args.timeout) as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"InfluxDB returned HTTP {response.status}")


class JeedomHandler(BaseHTTPRequestHandler):
    server_version = "JeedomInfluxBridge/2.0"

    def log_message(self, fmt, *args):
        logging.debug("%s - %s", self.address_string(), fmt % args)

    def send_text(self, status, message):
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed_url = parse.urlparse(self.path)
        if parsed_url.path != "/updateData":
            self.send_text(404, "Not found")
            return

        query = parse.parse_qs(parsed_url.query, keep_blank_values=True)
        cmd_id_values = query.get("cmd_id")
        val_values = query.get("val")
        if not cmd_id_values or not val_values:
            self.send_text(400, "Missing cmd_id or val")
            return

        cmd_id = cmd_id_values[0].strip()
        value = val_values[0].strip()
        if not cmd_id or not value:
            self.send_text(400, "Empty cmd_id or val")
            return

        try:
            self.server.bridge.write(cmd_id, value)
        except LookupError as error:
            logging.warning("Unknown Jeedom command: %s", error)
            self.send_text(404, str(error))
            return
        except (ValueError, TypeError) as error:
            logging.warning("Invalid request for cmd_id %s: %s", cmd_id, error)
            self.send_text(400, str(error))
            return
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace").strip()
            logging.error("InfluxDB HTTP error %s: %s", error.code, detail)
            self.send_text(502, f"InfluxDB HTTP error {error.code}")
            return
        except (URLError, TimeoutError, OSError) as error:
            logging.error("Cannot reach InfluxDB: %s", error)
            self.send_text(502, "Cannot reach InfluxDB")
            return

        logging.info("Stored cmd_id=%s value=%s", cmd_id, value)
        self.send_text(200, "OK")


def resolve_devices_file(args):
    script_dir = Path(__file__).resolve().parent
    if args.devices:
        return Path(args.devices).expanduser().resolve()

    candidate = script_dir / "devices.json"
    if candidate.is_file():
        return candidate

    return (script_dir / DEFAULT_DEVICE_FILE).resolve()


def main():
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    devices_file = resolve_devices_file(args)
    try:
        devices = load_devices(devices_file)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        logging.critical("Cannot load device mapping %s: %s", devices_file, error)
        return 1

    bridge = JeedomInfluxBridge(args, devices)
    server = ThreadingHTTPServer((args.listen, args.port), JeedomHandler)
    server.bridge = bridge

    logging.info(
        "Started Jeedom-InfluxDB bridge on %s:%d using %s",
        args.listen or "0.0.0.0",
        args.port,
        devices_file,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Stopping Jeedom-InfluxDB bridge")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
