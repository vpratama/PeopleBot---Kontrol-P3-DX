import serial
import struct
import threading
import time
import tkinter as tk

# === KONFIGURASI SERIAL & KECEPATAN UJI ===
PORT = 'COM3'
BAUDRATE = 9600
KECEPATAN_MAJU = 5000   # mm/s (kedua roda sinkron; naikkan bertahap jika terlalu pelan)
KECEPATAN_PUTAR = 50   # deg/s (kecepatan rotasi kiri/kanan)

# === PERINTAH DASAR P2OS/ARCOS ===
CMD_SYNC0  = bytes.fromhex('FA FB 03 00 00 00')
CMD_SYNC1  = bytes.fromhex('FA FB 03 01 00 01')
CMD_SYNC2  = bytes.fromhex('FA FB 03 02 00 02')
CMD_OPEN   = bytes.fromhex('FA FB 03 01 00 01')
CMD_CLOSE  = bytes.fromhex('FA FB 03 02 00 02')
CMD_PULSE  = bytes.fromhex('FA FB 03 00 00 00')
CMD_STOP   = bytes.fromhex('FA FB 03 1D 00 1D')


def hitung_checksum(body: bytes) -> bytes:
    """Menghitung checksum 16-bit big-endian standar protokol P2OS/ARCOS."""
    c = 0
    n = len(body)
    i = 0
    while i + 1 < n:
        c += (body[i] << 8) | body[i + 1]
        c &= 0xFFFF
        i += 2
    if n % 2 == 1:
        c ^= body[n - 1]
    return struct.pack('>H', c)


def buat_paket_int(cmd: int, nilai: int) -> bytes:
    """Membungkus perintah 1 argumen integer (0x3B positif, 0x1B negatif)."""
    if nilai >= 0:
        arg_type = 0x3B
        arg_bytes = struct.pack('<H', nilai)
    else:
        arg_type = 0x1B
        arg_bytes = struct.pack('<H', abs(nilai))

    body = bytes([cmd, arg_type]) + arg_bytes
    chk = hitung_checksum(body)
    pkt_len = len(body) + 2
    return b'\xFA\xFB' + bytes([pkt_len]) + body + chk


class UjiGerakPeopleBot:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Uji Gerak Dasar PeopleBot (COM3)")
        self.root.geometry("430x270")
        self.root.resizable(False, False)

        self.ser = None
        self.lock = threading.Lock()
        self.running = True
        self.tombol_aktif = set()

        # Tampilan panduan singkat
        lbl_judul = tk.Label(root, text="KONTROL KEYBOARD DASAR PEOPLEBOT", font=("Segoe UI", 11, "bold"))
        lbl_judul.pack(pady=(12, 4))

        panduan = (
            "Tahan tombol untuk bergerak, lepas untuk BERHENTI:\n\n"
            "  [W] / [Panah Atas]    : Maju Lurus (Kedua Roda)\n"
            "  [S] / [Panah Bawah]   : Mundur Lurus (Kedua Roda)\n"
            "  [A] / [Panah Kiri]    : Putar Kiri\n"
            "  [D] / [Panah Kanan]   : Putar Kanan\n"
            "  [SPACE]               : REM DARURAT (STOP)"
        )
        lbl_info = tk.Label(root, text=panduan, justify="left", font=("Consolas", 9))
        lbl_info.pack(pady=6)

        self.lbl_status = tk.Label(root, text="Menghubungkan ke COM3...", fg="blue", font=("Segoe UI", 10, "bold"))
        self.lbl_status.pack(pady=10)

        self.hubungkan_robot()

        # Bind tombol tekan & lepas
        self.root.bind("<KeyPress>", self.saat_tombol_ditekan)
        self.root.bind("<KeyRelease>", self.saat_tombol_dilepas)
        self.root.bind("<FocusOut>", self.henti_darurat)
        self.root.protocol("WM_DELETE_WINDOW", self.tutup_aplikasi)

    def kirim_paket(self, paket: bytes):
        if self.ser and self.ser.is_open:
            with self.lock:
                self.ser.write(paket)

    def hubungkan_robot(self):
        try:
            self.ser = serial.Serial(PORT, BAUDRATE, timeout=0.1)
            time.sleep(0.2)
            self.ser.write(CMD_CLOSE)
            time.sleep(0.15)
            for cmd in (CMD_SYNC0, CMD_SYNC1, CMD_SYNC2):
                self.ser.write(cmd)
                time.sleep(0.15)
            self.ser.write(CMD_OPEN)
            time.sleep(0.15)

            # Aktifkan driver motor (ENABLE = 0x04, arg = 1)
            self.ser.write(buat_paket_int(0x04, 1))
            time.sleep(0.1)
            self.ser.write(CMD_PULSE)

            self.lbl_status.config(text="SIAP (Tekan tombol fisik MOTORS di robot)", fg="green")

            # Thread detak jantung PULSE tiap 0.4 detik
            threading.Thread(target=self.loop_heartbeat, daemon=True).start()
        except Exception as e:
            self.lbl_status.config(text=f"Gagal buka {PORT}: {e}", fg="red")

    def loop_heartbeat(self):
        while self.running:
            try:
                self.kirim_paket(CMD_PULSE)
            except Exception:
                pass
            time.sleep(0.40)

    def perbarui_gerak(self):
        vel = 0
        rvel = 0

        if any(k in self.tombol_aktif for k in ("w", "up")):
            vel += KECEPATAN_MAJU
        if any(k in self.tombol_aktif for k in ("s", "down")):
            vel -= KECEPATAN_MAJU
        if any(k in self.tombol_aktif for k in ("a", "left")):
            rvel += KECEPATAN_PUTAR
        if any(k in self.tombol_aktif for k in ("d", "right")):
            rvel -= KECEPATAN_PUTAR

        # Kirim VEL (0x0B) untuk lurus & RVEL (0x15) untuk rotasi
        self.kirim_paket(buat_paket_int(0x0B, vel))
        self.kirim_paket(buat_paket_int(0x15, rvel))

        if vel == 0 and rvel == 0:
            self.lbl_status.config(text="STATUS: BERHENTI (VEL=0, RVEL=0)", fg="black")
        else:
            self.lbl_status.config(text=f"GERAK: VEL={vel} mm/s | RVEL={rvel} deg/s", fg="darkorange")

    def saat_tombol_ditekan(self, event):
        k = event.keysym.lower()
        if k == "space":
            self.henti_darurat()
            return
        # Abaikan auto-repeat OS agar tidak membanjiri serial 9600 bps
        if k in self.tombol_aktif:
            return
        self.tombol_aktif.add(k)
        self.perbarui_gerak()

    def saat_tombol_dilepas(self, event):
        k = event.keysym.lower()
        if k in self.tombol_aktif:
            self.tombol_aktif.discard(k)
            self.perbarui_gerak()

    def henti_darurat(self, _event=None):
        self.tombol_aktif.clear()
        self.kirim_paket(CMD_STOP)
        self.kirim_paket(buat_paket_int(0x0B, 0))
        self.kirim_paket(buat_paket_int(0x15, 0))
        self.lbl_status.config(text="STATUS: REM / BERHENTI", fg="red")

    def tutup_aplikasi(self):
        self.running = False
        try:
            self.henti_darurat()
            time.sleep(0.1)
            self.kirim_paket(buat_paket_int(0x04, 0))  # Kunci motor kembali
            time.sleep(0.1)
            self.kirim_paket(CMD_CLOSE)
            if self.ser and self.ser.is_open:
                self.ser.close()
        except Exception:
            pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = UjiGerakPeopleBot(root)
    root.mainloop()