# CodyLab AI results -> counting on a Raspberry Pi Pico W
#
# The camera says WHAT it is. The IR sensor says WHEN to count it.
# Nothing is counted unless both agree.
#
# This version also pushes the counts to a Blynk dashboard.
#
# Save on the Pico as main.py.
# Needs /lib/umqtt/simple.py, /lib/lcd_api.py and /lib/pico_i2c_lcd.py,
# and for Blynk, urequests:  mip.install("urequests")
#
# Wiring:
#   LCD (I2C)   SDA -> GP10   SCL -> GP11   VCC -> 5V(VBUS)   GND -> GND
#   IR sensor   OUT -> GP14   VCC -> 3V3    GND -> GND
#   button      one leg -> GP13, other leg -> GND
#   buzzer      S -> GP12     - -> GND      (+ -> 3V3 on 3-pin modules)

import time

import network
import ujson
from machine import I2C, Pin
from umqtt.simple import MQTTClient

# ---- EDIT THESE ----
SSID = "your-wifi"          # 2.4 GHz only - the Pico can't see 5 GHz
PASSWORD = "your-password"
CLASS_A = "Class 1"         # exactly as spelled in Teachable Machine
CLASS_B = "Class 2"
CLASS_C = "Class 3"

# Blynk. Leave the token empty ("") and everything below is skipped - the
# script then behaves exactly like the version without Blynk.
BLYNK_TOKEN = ""            # Device Info -> AuthToken in the Blynk console
BLYNK_SERVER = "sgp1.blynk.cloud"   # your region's server, see the console
# -------------------------

# Which virtual pin each number goes to. Create these as datastreams on the
# Blynk template first, or the values arrive and are thrown away.
BLYNK_PIN_A = "V0"
BLYNK_PIN_B = "V1"
BLYNK_PIN_C = "V2"
BLYNK_PIN_LAST = "V3"       # the name of the last thing counted (String)

# Counts can arrive faster than an HTTPS request completes, so updates are
# coalesced: a count marks the totals dirty and the main loop sends at most
# one request this often, carrying whatever the totals are by then. Sending
# inside on_ir_trigger() instead would block the loop for a second or two and
# lose any object crossing the beam during it.
BLYNK_MIN_GAP_MS = 2000

BROKER = "broker.hivemq.com"
TOPIC = b"codylab/2c5b42/ai"    # must match the CodyLab block exactly
CLIENT_ID = b"pico2c5b42"       # must be unique on a public broker

# Most IR obstacle modules pull their output LOW when something is in front
# of them; a few do the opposite. On startup this script prints what the pin
# reads with nothing in the way - if that says "blocked", flip this to False.
IR_ACTIVE_LOW = True

# How long after a count before the sensor may count again. Swallows the
# jitter as an object's edge crosses the beam. The beam must also go clear
# in between, so this is only a floor, not the spacing between objects.
IR_COOLDOWN_MS = 300

# How old the camera's last word may be before we stop trusting it. CodyLab
# repeats the current result every 2 seconds, so 3 seconds allows one missed
# repeat. Beyond that an IR trigger is ignored rather than counted against a
# class the camera may have lost - which is also what covers the camera being
# stopped, the tab closed, the laptop asleep or the WiFi dead.
CLASS_STALE_MS = 3000

BUTTON_DEBOUNCE_MS = 200

lcd_i2c = I2C(1, sda=Pin(10), scl=Pin(11), freq=400000)
ir = Pin(14, Pin.IN, Pin.PULL_UP)
button = Pin(13, Pin.IN, Pin.PULL_UP)
buzzer = Pin(12, Pin.OUT)

counts = {CLASS_A: 0, CLASS_B: 0, CLASS_C: 0}
last_counted = ""

# What the camera last told us, and when. None means "nothing recognised".
seen_class = None
seen_at = 0

ir_was_blocked = False
ir_last_count = 0
button_was_down = False
button_last = 0

lcd = None

blynk_dirty = False   # totals changed and haven't been sent yet
blynk_last = 0
requests = None       # the HTTP module, or None when Blynk is off


def blynk_setup():
    """Load the HTTP module, once, only if a token was filled in. A missing
    urequests is not fatal - the counter works, it just doesn't report."""
    global requests
    if not BLYNK_TOKEN:
        print("Blynk: no token, not reporting")
        return
    try:
        import urequests
        requests = urequests
    except ImportError:
        try:
            import requests as _r
            requests = _r
        except ImportError:
            print("Blynk: urequests not installed - run mip.install('urequests')")
            return
    print("Blynk: reporting to", BLYNK_SERVER)


def _quote(text):
    """Enough URL-escaping for a class name in a query string."""
    out = ""
    for ch in str(text):
        if ch.isalpha() or ch.isdigit() or ch in "-_.":
            out += ch
        else:
            out += "%%%02X" % ord(ch)
    return out


def blynk_send():
    """One request carrying all four values. Failures are printed and
    forgotten - the next count will try again."""
    global blynk_last
    if requests is None:
        return
    url = (
        "https://{}/external/api/batch/update?token={}"
        "&{}={}&{}={}&{}={}&{}={}"
    ).format(
        BLYNK_SERVER,
        BLYNK_TOKEN,
        BLYNK_PIN_A, counts[CLASS_A],
        BLYNK_PIN_B, counts[CLASS_B],
        BLYNK_PIN_C, counts[CLASS_C],
        BLYNK_PIN_LAST, _quote(last_counted or "-"),
    )
    resp = None
    try:
        resp = requests.get(url)
        if resp.status_code != 200:
            print("Blynk: server said", resp.status_code, resp.text)
    except Exception as err:
        print("Blynk: send failed:", err)
    finally:
        # urequests leaks the socket if the response is never closed, and a
        # Pico runs out of them after a few dozen requests.
        if resp is not None:
            resp.close()
    blynk_last = time.ticks_ms()


def blynk_poll():
    """Send at most one request every BLYNK_MIN_GAP_MS, so a burst of counts
    becomes one update rather than one request each."""
    global blynk_dirty
    if not blynk_dirty or requests is None:
        return
    if time.ticks_diff(time.ticks_ms(), blynk_last) < BLYNK_MIN_GAP_MS:
        return
    blynk_dirty = False
    blynk_send()


def beep(times=1, ms=100):
    for i in range(times):
        buzzer.value(1)
        time.sleep_ms(ms)
        buzzer.value(0)
        if i + 1 < times:
            time.sleep_ms(ms)


def lcd_setup():
    """Find the LCD's I2C address and start it. Those backpacks are split
    between 0x27 and 0x3F, so scan rather than hardcode. A missing or badly
    wired display is not fatal - counting carries on in the shell."""
    global lcd
    try:
        from pico_i2c_lcd import I2cLcd

        found = lcd_i2c.scan()
        if not found:
            print("no LCD found on GP10/GP11 - carrying on without it")
            return
        print("LCD at", hex(found[0]))
        lcd = I2cLcd(lcd_i2c, found[0], 2, 16)
        lcd.clear()
    except Exception as err:
        print("LCD setup failed, carrying on without it:", err)
        lcd = None


def lcd_write(line1, line2):
    if lcd is None:
        return
    try:
        lcd.move_to(0, 0)
        lcd.putstr("{:<16}".format(line1[:16]))
        lcd.move_to(0, 1)
        lcd.putstr("{:<16}".format(line2[:16]))
    except Exception as err:
        # A wire pulled out mid-lesson shouldn't stop the counting.
        print("LCD write failed:", err)


def show_counts(line2=None):
    line1 = "A:{} B:{} C:{}".format(counts[CLASS_A], counts[CLASS_B], counts[CLASS_C])
    if line2 is None:
        line2 = "last: " + last_counted if last_counted else "ready"
    lcd_write(line1, line2)


def connect_wifi():
    lcd_write("Counter", "wifi...")
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(SSID, PASSWORD)
        for _ in range(40):  # 20 seconds
            if wlan.isconnected():
                break
            time.sleep(0.5)
    if not wlan.isconnected():
        raise RuntimeError("wifi failed - check SSID and password")
    print("wifi ok", wlan.ifconfig()[0])


def on_message(topic, msg):
    """The camera only ever updates what we THINK is there. It never counts."""
    global seen_class, seen_at
    try:
        data = ujson.loads(msg)
    except ValueError:
        return  # not one of ours
    name = data.get("class", "none")
    confidence = data.get("confidence", 0)
    # confidence 0 is CodyLab's stop message, whatever the class is called.
    if confidence > 0 and name in counts:
        seen_class = name
        seen_at = time.ticks_ms()
    else:
        seen_class = None


def current_class():
    """The class we're willing to count right now, or None."""
    if seen_class is None:
        return None
    if time.ticks_diff(time.ticks_ms(), seen_at) > CLASS_STALE_MS:
        return None
    return seen_class


def on_ir_trigger():
    global last_counted, blynk_dirty
    name = current_class()
    if name is None:
        # No class, no count. Two short beeps so a miss is audible
        # without watching the screen.
        print("IR triggered -> ignored, nothing recognised")
        beep(2, 60)
        show_counts("ignored: no AI")
        return
    counts[name] += 1
    last_counted = name
    print("IR triggered ->", name, "=", counts[name], "|", counts)
    beep(1, 100)
    show_counts()
    blynk_dirty = True


def ir_blocked():
    return ir.value() == 0 if IR_ACTIVE_LOW else ir.value() == 1


def poll_ir():
    """Count on the clear -> blocked edge. On the level instead, an object
    sitting in the beam would count fifty times a second."""
    global ir_was_blocked, ir_last_count
    blocked = ir_blocked()
    now = time.ticks_ms()
    if blocked and not ir_was_blocked:
        if time.ticks_diff(now, ir_last_count) > IR_COOLDOWN_MS:
            ir_last_count = now
            on_ir_trigger()
    ir_was_blocked = blocked


def poll_button():
    """GP13 to GND with the internal pull-up, so down reads 0."""
    global button_was_down, button_last, last_counted, blynk_dirty
    down = button.value() == 0
    now = time.ticks_ms()
    if down and not button_was_down:
        if time.ticks_diff(now, button_last) > BUTTON_DEBOUNCE_MS:
            button_last = now
            for name in counts:
                counts[name] = 0
            last_counted = ""
            print("reset ->", counts)
            beep(1, 200)
            show_counts("reset")
            blynk_dirty = True
    button_was_down = down


def connect_mqtt():
    lcd_write("Counter", "mqtt...")
    client = MQTTClient(CLIENT_ID, BROKER, keepalive=30)
    client.set_callback(on_message)
    client.connect()
    client.subscribe(TOPIC)
    print("mqtt ok, listening on", TOPIC)
    return client


PING_INTERVAL_MS = 20000  # comfortably inside the 30s keepalive above

lcd_setup()
blynk_setup()
show_counts("starting...")
print("IR pin reads", ir.value(), "->", "blocked" if ir_blocked() else "clear")
print("(with nothing in front of the sensor that should say clear;")
print(" if it says blocked, set IR_ACTIVE_LOW to the other value)")

connect_wifi()
client = connect_mqtt()
last_sent = time.ticks_ms()  # subscribing counts as our first outgoing packet
ir_was_blocked = ir_blocked()  # don't count whatever is already in the beam
show_counts()

while True:
    try:
        client.check_msg()  # returns straight away when nothing is waiting

        # umqtt.simple does NOT ping for you, and this script only
        # subscribes, so without our own ping the broker sees no traffic at
        # all and drops the "dead" connection after about 45s - silently
        # losing every message published during each reconnect.
        if time.ticks_diff(time.ticks_ms(), last_sent) >= PING_INTERVAL_MS:
            client.ping()
            last_sent = time.ticks_ms()

        poll_ir()
        poll_button()
        blynk_poll()
    except OSError:
        print("mqtt dropped, reconnecting")
        show_counts("mqtt lost...")
        client = None
        while client is None:
            time.sleep(2)
            poll_button()  # a reset still works while we're offline
            try:
                # A dropped MQTT connection can mean the WiFi link died, and
                # network.WLAN does not rejoin on its own.
                connect_wifi()
                client = connect_mqtt()
            except Exception as err:
                # Broker refusals raise MQTTException, not OSError - catch
                # both or the script stops on the failure it exists to survive.
                print("reconnect failed, trying again:", err)
        last_sent = time.ticks_ms()
        seen_class = None  # we were deaf; don't count against a stale class
        show_counts()
    # 20ms, not 100ms: an object can cross the beam in well under a tenth of
    # a second, and a missed edge is a missed count.
    time.sleep_ms(20)
