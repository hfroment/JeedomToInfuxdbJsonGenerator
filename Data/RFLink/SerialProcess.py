import logging
import multiprocessing
import time
import queue

import serial


class SerialProcess(multiprocessing.Process):
    def __init__(self, messageQ, commandQ, config) -> None:
        self.logger = logging.getLogger('RFLinkGW.SerialProcessing')
        self.logger.info("Starting...")
        multiprocessing.Process.__init__(self)
        self.__messageQ = messageQ
        self.__commandQ = commandQ
        self.gatewayPort = config['rflink_tty_device']
        self.sp = serial.Serial()
        self.processing_exception = config['rflink_direct_output_params']
        self.processing_signed = config['rflink_signed_output_params']
        self.processing_wdir = config['rflink_wdir_output_params']

    def close(self) -> None:
        if self.sp.is_open:
            self.sp.close()
        self.logger.debug('Serial closed')
        self.log2Mqtt('Serial closed')

    def prepare_output(self, data_in) -> list:
        out = []
        try:
            data = data_in.decode("ascii").strip().strip(";").split(";")
        except UnicodeDecodeError:
            self.logger.warning("Ignoring non-ASCII RFLink frame")
            return out
        self.logger.debug("Received message:%s" % (data))
        if len(data) < 5 or data[0] != '20':
            return out
        try:
            family = data[2]
            parameters = {}
            for token in data[3:]:
                if "=" not in token:
                    continue
                key, value = token.split("=", 1)
                parameters[key] = value
            deviceId = parameters.get("ID")
            switch = parameters.get("SWITCH")
            if not deviceId:
                return out
            for key, value in parameters.items():
                if key in ("ID", "SWITCH"):
                    continue
                if key in self.processing_exception:
                    val = value
                elif key in self.processing_signed:
                    raw = int(value, 16)
                    if raw & 0x8000:
                        val = -(float(raw & 0x7FFF) / 10)
                    else:
                        val = float(raw) / 10
                elif key in self.processing_wdir:
                    val = int(value, 10) * 22.5
                else:
                    val = float(int(value, 16)) / 10
                if key == "CMD" and switch:
                    topic_out = "%s/%s/%s/READ/%s" % (family, deviceId, switch, key)
                else:
                    topic_out = "%s/%s/READ/%s" % (family, deviceId, key)
                self.logger.debug('set topic to: %s' % (topic_out))
                data_out = {
                    'method': 'publish',
                    'topic': topic_out,
                    'family': family,
                    'deviceId': deviceId,
                    'param': key,
                    'payload': val,
                    'qos': 0,
                    'timestamp': time.time()
                }
                out.append(data_out)
        except (TypeError, ValueError, KeyError) as e:
            self.logger.warning("Ignoring malformed RFLink frame %r: %s", data, e)
        return out

    def prepare_input(self, task):
        out_str =  '10;%s;%s;%s;%s;\n' % (task['family'], task['deviceId'], task['param'], task['payload'])
        self.logger.debug('Sending to serial:%s' % (out_str))
        return out_str

    def connect(self) -> None:
        if not self.sp.is_open:
            try:
                self.logger.info('Connecting to serial')
                self.log2Mqtt('Connecting to serial')
                time.sleep(1)
                self.sp = serial.Serial(self.gatewayPort, 57600, timeout=1)
                self.logger.debug('Serial connected')
                self.log2Mqtt('Serial connected to %s' % (self.gatewayPort))
            except Exception as e:
                self.logger.error('Serial port is closed %s' % (e))
                self.log2Mqtt('Serial port is closed %s' % (e))

    def log2Mqtt(self, cause) -> None:
        data_out = {
            'method': 'publish',
            'topic': 'info',
            'payload': cause,
            'qos': 0, 
            'timestamp': time.time()
        }   
        self.__messageQ.put(data_out)


    def run(self):
        self.connect()
        if self.sp.is_open:
            self.sp.flushInput()
        while True:
            try:
                task = self.__commandQ.get(timeout=0.05)
                if self.sp.is_open:
                    self.sp.write(self.prepare_input(task).encode('ascii'))
            except queue.Empty:
                pass
            except Exception as e:
                self.logger.error("Send error:%s" % (format(e)))
            try:
                if self.sp.is_open and self.sp.inWaiting() > 0:
                    data = self.sp.readline()
                    task_list = self.prepare_output(data)
                    for task in task_list:
                        self.logger.debug("Sending to Q:%s" % (task))
                        self.__messageQ.put(task)
                else:
                    time.sleep(0.01)
            except Exception as e:
                self.logger.error('Receive error: %s' % (e))
                self.connect()
