import time
import threading
from flask import Flask, render_template, jsonify, request
import RPi.GPIO as GPIO

# ================= GPIO 腳位設定 (BOARD 實體腳位模式) =================
TRIG_PIN = 29       # HC-SR04 Trig (原 BCM 5)
ECHO_PIN = 31       # HC-SR04 Echo (原 BCM 6，建議接分壓電阻)
LED_PIN = 11        # LED 正極     (原 BCM 17)
BUZZER_PIN = 13     # 蜂鳴器正極   (原 BCM 27)

# 感測距離閾值 (單位：公分)
PHONE_PRESENT_CM = 12.0   # 小於此距離視為「手機已放好」
PHONE_GONE_CM = 15.0      # 大於此距離視為「手機被拿走」
DEBOUNCE_SECONDS = 1.5    # 拿走超過 1.5 秒才觸發分心警報

# ================= 初始化硬體 =================
GPIO.setwarnings(False)
GPIO.setmode(GPIO.BOARD)
GPIO.setup(TRIG_PIN, GPIO.OUT)
GPIO.setup(ECHO_PIN, GPIO.IN)
GPIO.setup(LED_PIN, GPIO.OUT)
GPIO.setup(BUZZER_PIN, GPIO.OUT)

GPIO.output(TRIG_PIN, False)
GPIO.output(LED_PIN, False)

buzzer_pwm = GPIO.PWM(BUZZER_PIN, 1000)

# ================= 全域狀態 =================
lock = threading.Lock()
state = {
    "status": "IDLE",          # IDLE, FOCUSING, DISTRACTED, COMPLETED, PAUSED
    "set_seconds": 20,         # 預設 20 秒 (方便 Demo，網頁可自訂)
    "remaining_seconds": 20,
    "distance_cm": 999.0,
    "phone_present": False,
    "distraction_count": 0,
    "message": "請將手機放上感測區，然後點擊「開始專注」"
}

def measure_distance():
    """讀取 HC-SR04 超音波距離 (cm)，含超時保護"""
    GPIO.output(TRIG_PIN, True)
    time.sleep(0.00001)
    GPIO.output(TRIG_PIN, False)

    timeout_start = time.time()
    pulse_start = time.time()
    while GPIO.input(ECHO_PIN) == 0:
        pulse_start = time.time()
        if pulse_start - timeout_start > 0.04:
            return 999.0

    pulse_end = time.time()
    while GPIO.input(ECHO_PIN) == 1:
        pulse_end = time.time()
        if pulse_end - pulse_start > 0.04:
            return 999.0

    duration = pulse_end - pulse_start
    return round((duration * 34300) / 2, 1)

def beep(freq=1000, duration=0.15):
    buzzer_pwm.ChangeFrequency(freq)
    buzzer_pwm.start(50)
    time.sleep(duration)
    buzzer_pwm.stop()

def play_complete_sound():
    for freq in [800, 1000, 1200]:
        beep(freq, 0.15)
        time.sleep(0.05)

def hardware_loop():
    """背景執行緒：負責量測距離、更新倒數與控制 LED/蜂鳴器"""
    last_tick = time.time()
    away_start_time = None
    blink_toggle = False

    while True:
        dist = measure_distance()
        now = time.time()

        with lock:
            state["distance_cm"] = dist
            if dist < PHONE_PRESENT_CM:
                state["phone_present"] = True
            elif dist > PHONE_GONE_CM:
                state["phone_present"] = False

            current_status = state["status"]

            if current_status in ("IDLE", "PAUSED"):
                GPIO.output(LED_PIN, False)
                buzzer_pwm.stop()
                if current_status == "IDLE":
                    away_start_time = None

            elif current_status == "FOCUSING":
                GPIO.output(LED_PIN, True)
                buzzer_pwm.stop()

                if not state["phone_present"]:
                    if away_start_time is None:
                        away_start_time = now
                    elif now - away_start_time >= DEBOUNCE_SECONDS:
                        state["status"] = "DISTRACTED"
                        state["distraction_count"] += 1
                        state["message"] = "⚠️ 偵測到手機離開！請盡快放回感測區"
                        continue
                else:
                    away_start_time = None

                if now - last_tick >= 1.0:
                    last_tick = now
                    state["remaining_seconds"] -= 1

                    if state["remaining_seconds"] <= 0:
                        state["remaining_seconds"] = 0
                        state["status"] = "COMPLETED"
                        state["message"] = f"🎉 本輪專注完成！總分心次數：{state['distraction_count']} 次"
                        threading.Thread(target=play_complete_sound, daemon=True).start()

            elif current_status == "DISTRACTED":
                blink_toggle = not blink_toggle
                GPIO.output(LED_PIN, blink_toggle)
                if blink_toggle:
                    beep(1500, 0.1)

                if state["phone_present"]:
                    state["status"] = "FOCUSING"
                    state["message"] = "✅ 手機已放回，繼續專注！"
                    away_start_time = None
                    last_tick = now
                    buzzer_pwm.stop()

            elif current_status == "COMPLETED":
                blink_toggle = not blink_toggle
                GPIO.output(LED_PIN, blink_toggle)

        time.sleep(0.2)

# ================= Flask 路由 =================
app = Flask(__name__)

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/status", methods=["GET"])
def get_status():
    with lock:
        return jsonify(state)

@app.route("/api/start", methods=["POST"])
def start_timer():
    data = request.get_json(silent=True) or {}
    with lock:
        if state["status"] in ("IDLE", "COMPLETED"):
            secs = int(data.get("seconds", state["set_seconds"]))
            secs = max(5, min(secs, 5999))
            state["set_seconds"] = secs
            state["remaining_seconds"] = secs
            state["distraction_count"] = 0

        if not state["phone_present"]:
            state["message"] = "⚠️ 請先將手機放上感測區再開始！"
            return jsonify(state)

        state["status"] = "FOCUSING"
        state["message"] = "🔥 專注倒數中，加油！"
        return jsonify(state)

@app.route("/api/pause", methods=["POST"])
def pause_timer():
    with lock:
        if state["status"] in ("FOCUSING", "DISTRACTED"):
            state["status"] = "PAUSED"
            state["message"] = "⏸ 已暫停"
        return jsonify(state)

@app.route("/api/reset", methods=["POST"])
def reset_timer():
    data = request.get_json(silent=True) or {}
    with lock:
        secs = int(data.get("seconds", state["set_seconds"]))
        state["set_seconds"] = max(5, min(secs, 5999))
        state["remaining_seconds"] = state["set_seconds"]
        state["status"] = "IDLE"
        state["distraction_count"] = 0
        state["message"] = "請將手機放上感測區，然後點擊「開始專注」"
        return jsonify(state)

if __name__ == "__main__":
    try:
        t = threading.Thread(target=hardware_loop, daemon=True)
        t.start()
        print("=== 智慧專注番茄鐘啟動 (無 TM1637 版) ===")
        print("Listening on http://0.0.0.0:3000")
        app.run(host="0.0.0.0", port=3000, debug=False, use_reloader=False)
    finally:
        buzzer_pwm.stop()
        GPIO.cleanup()