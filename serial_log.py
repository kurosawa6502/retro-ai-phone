# 電話機（FreenoveのUSB-UARTの口）の記録を90秒間ファイルに書き出す
import glob, os, sys, time
import serial
ports = glob.glob('/dev/cu.wchusbserial*') + glob.glob('/dev/cu.usbserial*') + glob.glob('/dev/cu.SLAB*') + glob.glob('/dev/cu.usbmodem*')
print('見つかった口:', ports, ' / すべて:', glob.glob('/dev/cu.*'))
if not ports:
    print('USB-UARTの口が見つかりません。ケーブルを確かめてください'); sys.exit(1)
s = serial.Serial()
s.port = ports[0]; s.baudrate = 115200; s.timeout = 0.5
s.dtr = False; s.rts = False   # 電話機を再起動させないため
s.open()
out = os.path.expanduser('~/retro-phone-bridge/serial-log.txt')
SECS = int(sys.argv[1]) if len(sys.argv) > 1 else 90
print(f'記録中（{SECS}秒）… 今から受話器を上げてダイヤルしてください')
t = time.time()
with open(out, 'wb') as f:
    while time.time() - t < SECS:
        f.write(s.read(4096)); f.flush()
print('完了')
