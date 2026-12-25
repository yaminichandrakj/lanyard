"""An older Lanyard on a network that blocks GitHub's file servers: does it update itself?"""
import os, re, subprocess, sys, time
import xml.etree.ElementTree as ET
APP = 'com.btmouse.app'
os.makedirs('shots', exist_ok=True)
def adb(*a, t=200): return subprocess.run(['adb', *a], capture_output=True, text=True, timeout=t).stdout
def shot(n): open(f'shots/{n}.png', 'wb').write(subprocess.run(['adb', 'exec-out', 'screencap', '-p'], capture_output=True).stdout)
def nodes():
    adb('shell', 'uiautomator dump /sdcard/u.xml')
    try: return list(ET.fromstring(adb('exec-out', 'cat', '/sdcard/u.xml')).iter('node'))
    except ET.ParseError: return []
def tap(label, seconds=60, needed=True):
    end = time.time() + seconds
    while time.time() < end:
        for n in nodes():
            if n.get('text', '').lower() == label.lower():
                a, b, c, d = map(int, re.findall(r'\d+', n.get('bounds')))
                adb('shell', f'input tap {(a + c) // 2} {(b + d) // 2}'); print('tapped', label, flush=True); return True
        time.sleep(1)
    print('could not find', label, [n.get('text') for n in nodes() if n.get('text')], flush=True); shot('stuck')
    print(adb('logcat', '-d', '-s', 'InAppUpdateManager:V', 'AndroidRuntime:E'))
    if needed: sys.exit(1)
def version(): return re.search(r'versionName=(\S+)', adb('shell', 'dumpsys', 'package', APP)).group(1)
adb('shell', 'settings put global hide_error_dialogs 1')
print(adb('install', '-g', sys.argv[1]))
before = version(); print('before', before, flush=True)
adb('shell', f'am start -W -n {APP}/.MainActivity')
tap('Download and install', 90); time.sleep(3); shot('1-downloading')
tap('Allow from this source', 150); time.sleep(1); shot('2-permission'); adb('shell', 'input keyevent 4')
time.sleep(4); shot('3-installer'); tap('Update', 60)
end = time.time() + 120
while version() == before and time.time() < end: time.sleep(2)
after = version(); print('after', after)
print(adb('logcat', '-d', '-s', 'InAppUpdateManager:V'))
sys.exit(0 if after != before else 1)
