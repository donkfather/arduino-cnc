import serial, sys, time

PORT = "/dev/cu.usbmodem101"
BAUD = 115200

def read_all(ser, wait=1.0):
    time.sleep(wait)
    out = b""
    while ser.in_waiting:
        out += ser.read(ser.in_waiting)
        time.sleep(0.1)
    return out.decode(errors="replace")

def send(ser, cmd, wait=1.0):
    ser.write((cmd + "\n").encode())
    resp = read_all(ser, wait)
    print(f">>> {cmd}\n{resp.strip()}\n")
    return resp

ser = serial.Serial(PORT, BAUD, timeout=2)
print("Port opened, waiting for board reset...")
banner = read_all(ser, 2.5)
print(f"--- banner ---\n{banner.strip()}\n--------------")

if "Grbl" not in banner:
    # no banner yet — poke it
    ser.write(b"\r\n\r\n")
    banner = read_all(ser, 2.0)
    print(f"--- banner (retry) ---\n{banner.strip()}\n--------------")

status = send(ser, "?", 0.8)

if "Alarm" in status:
    print("Controller in ALARM state — unlocking with $X")
    send(ser, "$X", 1.0)
    send(ser, "?", 0.8)

# Z-axis test: relative mode, up 5mm, back down 5mm, restore absolute
send(ser, "G91", 0.5)
send(ser, "G0 Z5", 3.0)
send(ser, "G0 Z-5", 3.0)
send(ser, "G90", 0.5)
send(ser, "?", 0.8)

ser.close()
print("Done.")
