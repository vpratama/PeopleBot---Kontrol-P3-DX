import json
import socket
import struct
import threading
import time
import tkinter as tk

# === KONFIGURASI JARINGAN LOKAL (SESUAI KESEPAKATAN UDP) ===
UDP_SENSOR_IP   = "127.0.0.1"
UDP_SENSOR_PORT = 5005   # Input dari Sensor_Aggregator.py

UDP_MOTOR_IP    = "127.0.0.1"
UDP_MOTOR_PORT  = 5006   # Output ke watchdog_PeopleBot.py

# === FORMAT PAKET BINER DARI Sensor_Aggregator.py (89 BYTE) ===
BINARY_MAGIC        = b"PB"
STRUCT_PAYLOAD_FMT  = "<dIBBB24H3ffIhh"
STRUCT_PAYLOAD_SIZE = struct.calcsize(STRUCT_PAYLOAD_FMT)  # 87 byte
BUMPER_MASKS        = (0x02, 0x04, 0x08, 0x10, 0x20)

# Daftar ID sonar aktif (ID 22 dikecualikan karena fisiknya mati)
SONAR_DEPAN_IDS    = (0, 1, 2, 3, 4, 5, 6, 7, 16, 17, 18, 19, 20, 21, 23)
SONAR_BELAKANG_IDS = (8, 9, 10, 11, 12, 13, 14, 15)

# === PARAMETER KECEPATAN & ZONA ANTI-TABRAK (UJI LANTAI) ===
VEL_NORMAL      = 300    # mm/s saat jalan bebas (>= 1000 mm), sama dengan batas watchdog
VEL_MERAYAP     = 100     # mm/s kecepatan minimum saat melambat dekat halangan
RVEL_NORMAL     = 30     # deg/s kecepatan putar

JARAK_LAMBAT_MM = 1000   # Mulai turunkan kecepatan di bawah 100 cm
JARAK_REM_MM    = 500    # Berhenti total di bawah 50 cm
SENSOR_TIMEOUT  = 0.60   # Jika data sensor berhenti > 0.6s, paksa rem


def urai_paket_biner_pb(raw_bytes: bytes):
    """Membongkar paket biner 81 byte ('PB' + <dIBBB24H3ff) dari Sensor_Aggregator.py."""
    if not raw_bytes.startswith(BINARY_MAGIC):
        return None
    if len(raw_bytes) != len(BINARY_MAGIC) + STRUCT_PAYLOAD_SIZE:
        return None

    body = raw_bytes[len(BINARY_MAGIC):]
    unpacked = struct.unpack(STRUCT_PAYLOAD_FMT, body)

    bmp_f_raw = unpacked[3]
    bmp_r_raw = unpacked[4]
    sonars = unpacked[5:29]  # 24 kanal sonar (ID 00..23) dalam mm
    ox, oy, otheta = unpacked[29], unpacked[30], unpacked[31]
    volt = unpacked[32]
    sonar_ok_mask = unpacked[33]
    lvel = unpacked[34]
    rvel = unpacked[35]

    valid_front = [
        sonars[i] for i in SONAR_DEPAN_IDS
        if (sonar_ok_mask & (1 << i)) and 0 < sonars[i] < 65000
    ]
    valid_rear = [
        sonars[i] for i in SONAR_BELAKANG_IDS
        if (sonar_ok_mask & (1 << i)) and 0 < sonars[i] < 65000
    ]

    return {
        "front_min": min(valid_front) if valid_front else 0,
        "rear_min": min(valid_rear) if valid_rear else 0,
        "bmp_f": any(bmp_f_raw & m for m in BUMPER_MASKS),
        "bmp_r": any(bmp_r_raw & m for m in BUMPER_MASKS),
        "volt": round(volt, 1),
        "odom": (round(ox, 1), round(oy, 1), round(otheta, 1)),
        "lvel": lvel,
        "rvel": rvel,
    }


class KontrolIntegrasiApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Kontrol Terintegrasi PeopleBot (UDP 5005 -> 5006)")
        self.root.geometry("500x350")
        self.root.resizable(False, False)

        self.running = True
        self.lock = threading.Lock()
        self.tombol_aktif = set()

        # State sensor terbaru dari UDP 5005
        self.front_min = -1
        self.rear_min = -1
        self.bmp_front = False
        self.bmp_rear = False
        self.volt = 0.0
        self.odom = (0.0, 0.0, 0.0)
        self.lvel = 0
        self.rvel = 0
        self.last_sensor_time = 0.0
        self.format_sensor_ok = False

        # Socket pengirim perintah ke watchdog (UDP 5006)
        self.sock_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # === TAMPILAN UI ===
        tk.Label(
            root,
            text="KONTROL INTEGRASI & ANTI-TABRAK PEOPLEBOT",
            font=("Segoe UI", 11, "bold"),
        ).pack(pady=(10, 4))

        panduan = (
            "Tahan tombol untuk jalan, lepas untuk BERHENTI:\n"
            "  [W / Atas] Maju   |  [S / Bawah] Mundur\n"
            "  [A / Kiri] Kiri   |  [D / Kanan] Kanan   |  [SPACE] REM DARURAT"
        )
        tk.Label(root, text=panduan, justify="left", font=("Consolas", 9)).pack(pady=4)

        self.lbl_sensor = tk.Label(
            root, text="Sensor UDP 5005: Menunggu data...", font=("Consolas", 9), fg="blue"
        )
        self.lbl_sensor.pack(pady=(6, 2))

        self.lbl_telemetry = tk.Label(
            root, text="Baterai: --.- V | Odom: (0.0, 0.0, 0.0°)", font=("Consolas", 9), fg="#444444"
        )
        self.lbl_telemetry.pack(pady=(0, 6))

        self.lbl_zona = tk.Label(
            root, text="ZONA: MENUNGGU SENSOR", font=("Segoe UI", 11, "bold"), fg="gray"
        )
        self.lbl_zona.pack(pady=4)

        self.lbl_motor = tk.Label(
            root,
            text="Kirim ke UDP 5006 -> VEL: 0 mm/s | RVEL: 0 deg/s",
            font=("Consolas", 10, "bold"),
        )
        self.lbl_motor.pack(pady=8)

        # Jalankan thread penerima sensor (UDP 5005) & pengirim perintah (UDP 5006)
        threading.Thread(target=self.loop_terima_sensor, daemon=True).start()
        threading.Thread(target=self.loop_kirim_kontrol, daemon=True).start()

        self.root.bind("<KeyPress>", self.saat_tombol_ditekan)
        self.root.bind("<KeyRelease>", self.saat_tombol_dilepas)
        self.root.bind("<FocusOut>", self.rem_darurat)
        self.root.protocol("WM_DELETE_WINDOW", self.tutup_aplikasi)
        self.root.focus_force()

        self.perbarui_tampilan()

    def loop_terima_sensor(self):
        sock_rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock_rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock_rx.bind((UDP_SENSOR_IP, UDP_SENSOR_PORT))
        sock_rx.settimeout(0.5)

        while self.running:
            try:
                raw, _ = sock_rx.recvfrom(4096)
            except socket.timeout:
                continue
            except Exception:
                break

            hasil = None
            if raw.startswith(BINARY_MAGIC):
                hasil = urai_paket_biner_pb(raw)
                if hasil is None:
                    with self.lock:
                        self.format_sensor_ok = False
                    continue
            else:
                try:
                    obj = json.loads(raw.decode("utf-8"))
                    sonar_list = obj.get("sonar", [])
                    sonar_ok_list = obj.get("sonar_ok", [1] * len(sonar_list))
                    valid_front = [
                        sonar_list[i] for i in SONAR_DEPAN_IDS
                        if i < len(sonar_list) and i < len(sonar_ok_list)
                        and sonar_ok_list[i] and 0 < sonar_list[i] < 65000
                    ]
                    valid_rear = [
                        sonar_list[i] for i in SONAR_BELAKANG_IDS
                        if i < len(sonar_list) and i < len(sonar_ok_list)
                        and sonar_ok_list[i] and 0 < sonar_list[i] < 65000
                    ]
                    hasil = {
                        "front_min": min(valid_front) if valid_front else 0,
                        "rear_min": min(valid_rear) if valid_rear else 0,
                        "bmp_f": any(obj.get("bmp_f", [])),
                        "bmp_r": any(obj.get("bmp_r", [])),
                        "volt": obj.get("v", 0.0),
                        "odom": tuple(obj.get("odom", (0.0, 0.0, 0.0))),
                        "lvel": obj.get("lvel", 0),
                        "rvel": obj.get("rvel", 0),
                    }
                except Exception:
                    continue

            with self.lock:
                self.front_min = hasil["front_min"]
                self.rear_min = hasil["rear_min"]
                self.bmp_front = bool(hasil["bmp_f"])
                self.bmp_rear = bool(hasil["bmp_r"])
                self.volt = hasil["volt"]
                self.odom = hasil["odom"]
                self.lvel = hasil.get("lvel", 0)
                self.rvel = hasil.get("rvel", 0)
                self.last_sensor_time = time.time()
                self.format_sensor_ok = True

        sock_rx.close()

    def hitung_kecepatan_aman(self):
        with self.lock:
            front_min = self.front_min
            rear_min = self.rear_min
            bmp_front = self.bmp_front
            bmp_rear = self.bmp_rear
            format_sensor_ok = self.format_sensor_ok
            last_sensor_time = self.last_sensor_time
            tombol = set(self.tombol_aktif)

        vel = 0
        rvel = 0

        maju = "w" in tombol or "up" in tombol
        mundur = "s" in tombol or "down" in tombol
        kiri = "a" in tombol or "left" in tombol
        kanan = "d" in tombol or "right" in tombol

        if maju and not mundur:
            vel = VEL_NORMAL
        elif mundur and not maju:
            vel = -VEL_NORMAL

        if kiri and not kanan:
            rvel = -RVEL_NORMAL
        elif kanan and not kiri:
            rvel = RVEL_NORMAL

        # Jangan mengirim perintah sebelum format sensor pertama valid diterima.
        if not format_sensor_ok or last_sensor_time <= 0:
            return 0, 0, "ZONA: MENUNGGU SENSOR", "gray"

        # Data yang berhenti terlalu lama dianggap tidak aman.
        if time.time() - last_sensor_time > SENSOR_TIMEOUT:
            return 0, 0, "ZONA: SENSOR TIMEOUT - REM", "red"

        if vel > 0:
            if bmp_front:
                return 0, 0, "ZONA: BUMPER DEPAN - REM", "red"
            if 0 < front_min <= JARAK_REM_MM:
                return 0, 0, "ZONA: HALANGAN DEPAN - REM", "red"
            if 0 < front_min < JARAK_LAMBAT_MM:
                vel = min(vel, VEL_MERAYAP)
            if vel:
                return vel, rvel, "ZONA: AMAN - MAJU", "green"

        if vel < 0:
            if bmp_rear:
                return 0, 0, "ZONA: BUMPER BELAKANG - REM", "red"
            if 0 < rear_min <= JARAK_REM_MM:
                return 0, 0, "ZONA: HALANGAN BELAKANG - REM", "red"
            if 0 < rear_min < JARAK_LAMBAT_MM:
                vel = max(vel, -VEL_MERAYAP)
            if vel:
                return vel, rvel, "ZONA: AMAN - MUNDUR", "orange"

        # Saat berputar, hentikan total bila bumper arah gerak aktif.
        if rvel:
            return vel, rvel, "ZONA: AMAN - BERPUTAR", "blue"

        return 0, 0, "ZONA: AMAN - BERHENTI", "green"

    def loop_kirim_kontrol(self):
        while self.running:
            vel, rvel, _, _ = self.hitung_kecepatan_aman()
            paket = struct.pack("<hh", vel, rvel)
            try:
                self.sock_tx.sendto(paket, (UDP_MOTOR_IP, UDP_MOTOR_PORT))
            except Exception:
                pass
            time.sleep(0.05)  # Kirim 20 Hz agar watchdog motor tetap aktif

    def perbarui_tampilan(self):
        if not self.running:
            return
        vel, rvel, zona, warna = self.hitung_kecepatan_aman()
        self.lbl_sensor.config(
            text=f"FrontMin: {self.front_min} mm | RearMin: {self.rear_min} mm | BmpF: {self.bmp_front} | BmpR: {self.bmp_rear}"
        )
        ox, oy, oth = self.odom
        self.lbl_telemetry.config(
            text=f"Bat: {self.volt:.1f}V | vL:{self.lvel} vR:{self.rvel} | Odom: ({ox}, {oy}, {oth}°)"
        )
        self.lbl_zona.config(text=zona, fg=warna)
        self.lbl_motor.config(text=f"Kirim ke UDP 5006 -> VEL: {vel:+4d} mm/s | RVEL: {rvel:+3d} deg/s")

        self.root.after(100, self.perbarui_tampilan)

    def saat_tombol_ditekan(self, event):
        k = event.keysym.lower()
        if k == "space":
            self.rem_darurat()
            return
        with self.lock:
            self.tombol_aktif.add(k)

    def saat_tombol_dilepas(self, event):
        with self.lock:
            self.tombol_aktif.discard(event.keysym.lower())

    def rem_darurat(self, _event=None):
        with self.lock:
            self.tombol_aktif.clear()
        try:
            self.sock_tx.sendto(struct.pack("<hh", 0, 0), (UDP_MOTOR_IP, UDP_MOTOR_PORT))
        except Exception:
            pass

    def tutup_aplikasi(self):
        self.running = False
        self.rem_darurat()
        self.sock_tx.close()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = KontrolIntegrasiApp(root)
    root.mainloop()