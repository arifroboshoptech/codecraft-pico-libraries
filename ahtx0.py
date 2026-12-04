import time
from machine import I2C

class AHT20:
    def __init__(self, i2c, address=0x38):
        self.i2c = i2c
        self.addr = address
        self._init_sensor()

    def _init_sensor(self):
        time.sleep_ms(40)
        if self.addr not in self.i2c.scan():
            raise Exception("AHT20 not found on I2C bus")
        self.i2c.writeto(self.addr, b'\xBE\x08\x00')
        time.sleep_ms(10)

    def _trigger_measurement(self):
        self.i2c.writeto(self.addr, b'\xAC\x33\x00')
        time.sleep_ms(80)

    def read(self):
        self._trigger_measurement()
        data = self.i2c.readfrom(self.addr, 7)

        if (data[0] & 0x80) != 0:
            raise Exception("Sensor not ready")

        raw_humi = ((data[1] << 12) | (data[2] << 4) | (data[3] >> 4)) & 0xFFFFF
        raw_temp = ((data[3] & 0x0F) << 16) | (data[4] << 8) | data[5]

        humidity = (raw_humi * 100) / (1 << 20)
        temperature = ((raw_temp * 200) / (1 << 20)) - 50

        return temperature, humidity


