#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import platform
import random
import select
import sys
import threading
import time

import websocket
import certifi
import paho.mqtt.client as mqtt
from dotenv import load_dotenv

# Load konfigurasi dari file .env
load_dotenv()

VERBOSE = os.getenv('VERBOSE_SONAR', 'true').lower() in ('1', 'true', 'yes', 'on')

# --- KONFIGURASI BATAS KECEPATAN STATIS ---
MIN_SPEED = -50
MAX_SPEED = 50

# --- KONFIGURASI PID & PERLAMBATAN (REM) ---
PID_KP = 0.8
PID_KI = 0.05
PID_KD = 0.1
MAX_ACCEL = 5.0  # Batas maksimal perubahan kecepatan per siklus (anti-njeglek)

def hexdump(b: bytes | bytearray) -> str:
    return ' '.join(f'{x:02X}' for x in b)

def _stomp_escape(value: str) -> str:
    return value.replace('\\', '\\\\').replace('\r', '\\r').replace('\n', '\\n').replace(':', '\\c')

def _stomp_connect(ws, user, password, vhost):
    ws.send('CONNECT\naccept-version:1.2\nheart-beat:10000,10000\n'
            f'host:{_stomp_escape(vhost)}\nlogin:{_stomp_escape(user)}\n'
            f'passcode:{_stomp_escape(password)}\n\n\x00')
    response = ws.recv()
    if isinstance(response, bytes):
        response = response.decode('utf-8', errors='replace')
    response = response.replace('\r\n', '\n')
    if not response.startswith('CONNECTED\n'):
        raise ConnectionError(f'Web STOMP connection failed: {response[:200]}')

def _stomp_headers(frame):
    frame = frame.replace('\r\n', '\n').lstrip('\r\n')
    lines = frame.split('\n')
    headers = {}
    for line in lines[1:]:
        if not line.strip():
            break
        key, sep, value = line.partition(':')
        if sep:
            headers[key] = value
    return lines[0].strip(), headers, frame.split('\n\n', 1)[1] if '\n\n' in frame else ''

def parse_sensor_readings(raw_data):
    if isinstance(raw_data, (bytes, bytearray)):
        try:
            raw_data = raw_data.decode('ascii')
        except UnicodeDecodeError:
            return None
    fields = str(raw_data).strip().split(',')
    if len(fields) != 8:
        return None
    try:
        return [int(float(value.strip())) for value in fields]
    except ValueError:
        return None

# --- KELAS PENDUKUNG UNTUK PID & PERLAMBATAN ---
class PIDController:
    def __init__(self, kp, ki, kd, setpoint=0):
        self.kp = kp
        self.ki = ki
        self.kd = kd
        self.setpoint = setpoint
        self.integral = 0.0
        self.prev_error = 0.0
        self.last_time = time.time()

    def compute(self, measured_value, dt=None):
        if dt is None:
            now = time.time()
            dt = now - self.last_time
            self.last_time = now
        if dt <= 0: return 0.0
        error = self.setpoint - measured_value
        self.integral += error * dt
        derivative = (error - self.prev_error) / dt
        output = self.kp * error + self.ki * self.integral + self.kd * derivative
        self.prev_error = error
        return output

    def set_setpoint(self, sp):
        self.setpoint = sp
        self.integral = 0.0

class SpeedRamp:
    def __init__(self, max_accel):
        self.max_accel = max_accel
        self.current = 0.0

    def update(self, target, dt):
        max_change = self.max_accel * dt
        diff = target - self.current
        if diff > max_change: self.current += max_change
        elif diff < -max_change: self.current -= max_change
        else: self.current = target
        return self.current
# ------------------------------------------------

class SensorMqttPublisher:
    def __init__(self):
        self.host = os.getenv('RABBITMQ_MQTT_HOST', 'localhost')
        self.port = int(os.getenv('RABBITMQ_MQTT_PORT', '15675'))
        self.path = os.getenv('RABBITMQ_MQTT_PATH', '/ws')
        self.topic = os.getenv('RABBITMQ_MQTT_TOPIC', 'sensor')
        self.client = mqtt.Client(client_id=f'peoplebot-control-{os.getpid()}', transport='websockets')
        self.connected = threading.Event()
        self.connect_result = {'rc': None}

        def _on_connect(_client, _userdata, _flags, rc):
            self.connect_result['rc'] = rc
            self.connected.set()

        self.client.on_connect = _on_connect
        self.client.username_pw_set(os.getenv('RABBITMQ_USER', 'guest'), os.getenv('RABBITMQ_PASSWORD', 'guest'))
        self.client.ws_set_options(path=self.path)
        
        # Perbaikan SSL: Hanya pasang TLS jika bukan localhost
        if self.host not in ('localhost', '127.0.0.1'):
            self.client.tls_set(ca_certs=certifi.where())
            
        self.client.connect(self.host, self.port, keepalive=60)
        self.client.loop_start()

        if not self.connected.wait(timeout=10):
            self.close()
            raise TimeoutError('Timed out waiting for the RabbitMQ MQTT connection.')
        if self.connect_result['rc'] != 0:
            self.close()
            raise ConnectionError(f'RabbitMQ MQTT connection rejected (code {self.connect_result["rc"]}).')
        print(f'[MQTT] Connected to {"wss" if self.host not in ("localhost", "127.0.0.1") else "ws"}://{self.host}:{self.port}{self.path}', flush=True)

    def publish(self, readings, wait_for_delivery=True):
        payload = ','.join(map(str, readings))
        self.client.publish(self.topic, payload, qos=1)

    def close(self):
        try: self.client.disconnect()
        except Exception: pass
        try: self.client.loop_stop()
        except Exception: pass

if platform.system() == "Windows":
    import msvcrt
else:
    import termios
    import tty

class P3DXRobot:
    def __init__(self, port='/dev/ttyUSB0', baudrate=9600, sensor_callback=None):
        import serial
        self.ser = serial.Serial(port, baudrate, timeout=0.1)
        self.sensor_callback = sensor_callback
        self.sensor_buffer = bytearray()
        self.lock = threading.Lock()
        self.running = True
        self.connected = False
        self.reader_thread = None
        self.reader_running = False
        self.rabbit_conn = None
        self.rabbit_queue = os.getenv('RABBITMQ_QUEUE_TERMINAL', 'terminal')
        self.rabbit_lock = threading.Lock()

    def _calc_checksum(self, data: list[int]) -> int:
        c = 0
        n = len(data)
        i = 0
        while n > 1:
            c += (data[i] << 8) | data[i + 1]
            c &= 0xFFFF
            n -= 2
            i += 2
        if n > 0: c ^= data[i]
        return c

    def _send_packet(self, command_num: int, arg_type: int | None = None, arg_val: int | None = None):
        packet = [command_num]
        if arg_type is not None and arg_val is not None:
            packet.append(arg_type)
            packet.append(arg_val & 0xFF)
            packet.append((arg_val >> 8) & 0xFF)
        byte_count = len(packet) + 2
        full_packet = [0xFA, 0xFB, byte_count] + packet
        checksum = self._calc_checksum(packet)
        full_packet.append((checksum >> 8) & 0xFF)
        full_packet.append(checksum & 0xFF)
        sent_bytes = bytearray(full_packet)
        
        with self.lock: self.ser.write(sent_bytes)
        try: self._publish_terminal_event('send', sent_bytes)
        except Exception: pass

    # POIN 1 & 2: Perintah VEL2 (cmd=32) Per Roda
    def set_wheel_velocity(self, left: int, right: int):
        # 0x3B untuk angka positif, 0x1B untuk angka negatif
        type_left = 0x3B if left >= 0 else 0x1B
        type_right = 0x3B if right >= 0 else 0x1B
        
        # Format VEL2: [cmd, type_L, L_low, L_high, type_R, R_low, R_high]
        packet = [32, type_left, abs(left) & 0xFF, (abs(left) >> 8) & 0xFF, 
                  type_right, abs(right) & 0xFF, (abs(right) >> 8) & 0xFF]
        
        byte_count = len(packet) + 2
        full_packet = [0xFA, 0xFB, byte_count] + packet
        checksum = self._calc_checksum(packet)
        full_packet.append((checksum >> 8) & 0xFF)
        full_packet.append(checksum & 0xFF)
        sent_bytes = bytearray(full_packet)
        
        with self.lock: self.ser.write(sent_bytes)
        try: self._publish_terminal_event('send', sent_bytes)
        except Exception: pass

    def connect(self):
        print("Connecting to robot...")
        try: self._init_rabbit_publisher()
        except Exception: pass
        for sync_cmd in (0, 1, 2):
            self._send_packet(sync_cmd)
            time.sleep(0.1)
        self._send_packet(1)
        time.sleep(0.1)
        self._send_packet(4, arg_type=0x3B, arg_val=1)
        self.connected = True
        print("Robot connected and motors enabled.")
        try: self.start_reader()
        except Exception: pass

    def stop(self):
        self._send_packet(29)

    def pulse(self):
        self._send_packet(0)

    def disconnect(self):
        self.running = False
        self.reader_running = False
        if self.reader_thread and self.reader_thread.is_alive(): self.reader_thread.join(timeout=0.5)
        if self.connected: self._send_packet(2)
        self.ser.close()
        with self.rabbit_lock:
            try:
                if self.rabbit_conn:
                    self.rabbit_conn.send('DISCONNECT\n\n\x00')
                    self.rabbit_conn.close()
            except Exception: pass
            finally: self.rabbit_conn = None

    def start_reader(self):
        if self.reader_thread: return
        self.reader_running = True
        def _reader():
            while self.running and self.reader_running:
                try:
                    avail = self.ser.in_waiting
                    if avail > 0:
                        data = self.ser.read(avail)
                        if data:
                            self._publish_terminal_event('recv', data)
                            self._consume_sensor_data(data)
                    else: time.sleep(0.05)
                except Exception: time.sleep(0.5)
        self.reader_thread = threading.Thread(target=_reader, daemon=True)
        self.reader_thread.start()

    def _consume_sensor_data(self, data: bytes | bytearray):
        if self.sensor_callback is None: return
        self.sensor_buffer.extend(data)
        readings = parse_sensor_readings(self.sensor_buffer)
        if readings is not None:
            self.sensor_buffer.clear()
            self.sensor_callback(readings)
            return
        while b'\n' in self.sensor_buffer:
            line, _, remainder = self.sensor_buffer.partition(b'\n')
            self.sensor_buffer = bytearray(remainder)
            readings = parse_sensor_readings(line.rstrip(b'\r'))
            if readings is not None: self.sensor_callback(readings)
        if len(self.sensor_buffer) > 4096: self.sensor_buffer.clear()

    def _init_rabbit_publisher(self):
        url = os.getenv('RABBITMQ_WS_URL', 'ws://localhost:15674/ws')
        user = os.getenv('RABBITMQ_USER', 'guest')
        password = os.getenv('RABBITMQ_PASSWORD', 'guest')
        vhost = os.getenv('RABBITMQ_VHOST', '/')
        queue = os.getenv('RABBITMQ_QUEUE_TERMINAL', self.rabbit_queue)
        if self.rabbit_conn:
            try: self.rabbit_conn.close()
            except Exception: pass
            self.rabbit_conn = None
        try:
            # POIN 5: Perbaikan SSL di Web STOMP
            ssl_opt = {'ca_certs': certifi.where()} if 'localhost' not in url and '127.0.0.1' not in url else None
            conn = websocket.create_connection(url, timeout=5, subprotocols=['v12.stomp'], sslopt=ssl_opt)
            _stomp_connect(conn, user, password, vhost)
            self.rabbit_conn = conn
            self.rabbit_queue = queue
        except Exception as e:
            print(f"RabbitMQ Web STOMP publisher init failed: {e}")

    def _publish_terminal_event(self, direction: str, data: bytes | bytearray):
        if not self.rabbit_conn: self._init_rabbit_publisher()
        if not self.rabbit_conn: return
        payload = {'time': time.time(), 'dir': direction, 'hex': hexdump(data), 'text': data.decode('utf-8', errors='ignore')}
        try:
            with self.rabbit_lock:
                self.rabbit_conn.send(f'SEND\ndestination:/amq/queue/{self.rabbit_queue}\ncontent-type:application/json\n\n{json.dumps(payload)}\x00')
        except Exception:
            with self.rabbit_lock:
                try: self.rabbit_conn.close()
                except Exception: pass
                self.rabbit_conn = None

def get_key_nonblocking():
    if platform.system() == "Windows":
        if msvcrt.kbhit(): return msvcrt.getch().decode('utf-8', errors='ignore')
        return None
    try:
        if sys.stdin is None or not sys.stdin.isatty(): return None
    except (ValueError, OSError): return None
    try:
        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
    except (termios.error, ValueError, OSError): return None
    try:
        tty.setraw(fd)
        if select.select([sys.stdin], [], [], 0)[0]: return sys.stdin.read(1)
        return None
    finally: termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

def _simulate_sensor_data(publisher, state):
    while not state['should_quit']:
        readings = [random.randint(150, 5000) for _ in range(8)]
        publisher.publish(readings)
        for _ in range(10):
            if state['should_quit']: return
            time.sleep(0.1)

def main():
    serial_port = os.getenv('SERIAL_PORT', '/dev/ttyUSB0')
    serial_baudrate = int(os.getenv('SERIAL_BAUDRATE', '9600'))
    rabbitmq_ws_url = os.getenv('RABBITMQ_WS_URL', 'ws://localhost:15674/ws')
    rabbitmq_user = os.getenv('RABBITMQ_USER', 'guest')
    rabbitmq_password = os.getenv('RABBITMQ_PASSWORD', 'guest')
    rabbitmq_queue = os.getenv('RABBITMQ_QUEUE', 'robot_control')
    rabbitmq_vhost = os.getenv('RABBITMQ_VHOST', '/')
    serial_simulation = os.getenv('SERIAL_SIMULATION', 'false').strip().lower() in ('1', 'true', 'yes', 'on')
    sensor_simulation = os.getenv('SENSOR_SIMULATION', 'true').strip().lower() in ('1', 'true', 'yes', 'on')

    robot = None
    sensor_publisher = None
    state = {
        'left': 0, 'right': 0, 'should_quit': False,
        'emergency_stop': False,
        'last_sent_left': None, 'last_sent_right': None # POIN 3: Anti-Looping
    }
    
    target_left = 0
    target_right = 0

    try:
        try: sensor_publisher = SensorMqttPublisher()
        except Exception as e: print(f'[MQTT] Sensor publisher unavailable: {e}', flush=True)

        if serial_simulation:
            print('SERIAL_SIMULATION=true: serial disabled; printing to console.', flush=True)
        else:
            robot = P3DXRobot(port=serial_port, baudrate=serial_baudrate)
            robot.connect()

        print("\nP3-DX RabbitMQ Control Started")
        print(f"RabbitMQ Web STOMP: {rabbitmq_ws_url}")
        print("Press Z to quit\n")

        def process_command(message):
            nonlocal target_left, target_right
            msg = message.strip()
            if msg.upper() == 'RESET':
                state['emergency_stop'] = False
                target_left = 0
                target_right = 0
                state['last_sent_left'] = None
                state['last_sent_right'] = None
                if robot: robot.stop()
                print("[KONTROL] Reset dilakukan. Robot siap bergerak.", flush=True)
                return
            try:
                values = msg.split(',')
                if len(values) == 2:
                    raw_left, raw_right = map(int, values)
                    target_left = max(MIN_SPEED, min(raw_left, MAX_SPEED))
                    target_right = max(MIN_SPEED, min(raw_right, MAX_SPEED))
                    print(f"[KONTROL] Target diterima: L={target_left}, R={target_right}", flush=True)
            except ValueError:
                pass

        def rabbitmq_consumer():
            announced_subscription = False
            while not state['should_quit']:
                ws = None
                try:
                    # POIN 5: Perbaikan SSL Web STOMP
                    ssl_opt = {'ca_certs': certifi.where()} if 'localhost' not in rabbitmq_ws_url and '127.0.0.1' not in rabbitmq_ws_url else None
                    ws = websocket.create_connection(rabbitmq_ws_url, timeout=5, subprotocols=['v12.stomp'], sslopt=ssl_opt)
                    _stomp_connect(ws, rabbitmq_user, rabbitmq_password, rabbitmq_vhost)
                    ws.settimeout(1)
                    ws.send(f'SUBSCRIBE\nid:peoplebot-control\ndestination:/amq/queue/{rabbitmq_queue}\nack:auto\nreceipt:sub-1\n\n\x00')
                    if not announced_subscription:
                        print(f'Subscribed to RabbitMQ queue: {rabbitmq_queue}', flush=True)
                        announced_subscription = True

                    buffer = ''
                    while not state['should_quit']:
                        try: chunk = ws.recv()
                        except websocket.WebSocketTimeoutException: continue
                        if not chunk: raise ConnectionError('Connection closed.')
                        if isinstance(chunk, bytes): chunk = chunk.decode('utf-8', errors='replace')
                        buffer += chunk
                        while '\x00' in buffer:
                            frame, buffer = buffer.split('\x00', 1)
                            if not frame.strip(): continue
                            command, headers, body = _stomp_headers(frame)
                            if command == 'MESSAGE':
                                process_command(body.rstrip('\r\n'))
                            elif command == 'RECEIPT':
                                print(f'[RABBITMQ] Subscription confirmed.', flush=True)
                            elif command == 'ERROR':
                                raise ConnectionError(f"Broker error: {body.strip()}")
                except Exception as e:
                    if not state['should_quit']:
                        print(f'Web STOMP error: {e}; retrying...', flush=True)
                        time.sleep(2)
                finally:
                    if ws is not None:
                        try: ws.close()
                        except Exception: pass

        def watchdog():
            while robot is not None and robot.running and not state['should_quit']:
                robot.pulse()
                time.sleep(1.0)

        def control_loop():
            # (Catatan: PID dan Ramp disiapkan untuk integrasi encoder nanti)
            while not state['should_quit']:
                if state['emergency_stop']:
                    if robot and state['last_sent_left'] != 0:
                        robot.stop()
                        state['last_sent_left'] = 0
                        state['last_sent_right'] = 0
                    time.sleep(0.05)
                    continue

                # POIN 3: Hanya kirim perintah jika ada perubahan
                if target_left != state['last_sent_left'] or target_right != state['last_sent_right']:
                    if robot:
                        robot.set_wheel_velocity(target_left, target_right)
                    else:
                        print(f"[SIM] Kirim VEL2 ke motor: L={target_left}, R={target_right}", flush=True)
                    
                    state['last_sent_left'] = target_left
                    state['last_sent_right'] = target_right
                
                time.sleep(0.05)

        threading.Thread(target=rabbitmq_consumer, daemon=True).start()
        threading.Thread(target=control_loop, daemon=True).start()
        if sensor_publisher is not None and sensor_simulation:
            threading.Thread(target=_simulate_sensor_data, args=(sensor_publisher, state), daemon=True).start()
        if robot is not None:
            threading.Thread(target=watchdog, daemon=True).start()

        while not state['should_quit']:
            key = get_key_nonblocking()
            if key is not None and key.lower() == 'z':
                state['should_quit'] = True
                break
            time.sleep(0.05)

    except KeyboardInterrupt:
        print("\nShutdown requested...")
    except Exception as e:
        print(f"\nError: {e}")
    finally:
        state['should_quit'] = True
        if robot is not None:
            robot.disconnect()
            print("Disconnected.")
        else:
            print("Simulation ended.")
        if sensor_publisher is not None:
            sensor_publisher.close()

if __name__ == "__main__":
    main()