import ast
import ctypes
import datetime as dt
import io
import math
import operator
import os
import queue
import re
import subprocess
import threading
import time
import urllib.parse
import wave
import webbrowser

import numpy as np
import pyautogui
import pyttsx3
import sounddevice as sd
import speech_recognition as sr

try:
    from google import genai
except ImportError:
    genai = None


# ========================== CONFIGURATION ==========================

API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]

# True means Alfred processes commands only when it hears the word "Alfred".
# This is software wake-word filtering, NOT an offline wake-word detector.
REQUIRE_WAKE_WORD = True
WAKE_WORD = "alfred"

SAMPLE_RATE = 16000
CHUNK_DURATION = 0.2
SILENCE_THRESHOLD = 450       # Increase if background noise triggers recording.
MAX_SILENCE_CHUNKS = 6        # 1.2 seconds of silence ends an utterance.
MAX_RECORD_SECONDS = 12
MAX_IDLE_CHUNKS = 50          # Stop waiting after 10 seconds without speech.

# Replace these sample numbers with your own WhatsApp numbers (country code, no +).
CONTACTS = {
    "mom": "910000000000",
    "friend": "910000000000",
}

WEBSITES = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "whatsapp": "https://web.whatsapp.com",
    "instagram": "https://www.instagram.com",
    "github": "https://www.github.com",
    "gmail": "https://mail.google.com",
    "chatgpt": "https://chatgpt.com",
    "linkedin": "https://www.linkedin.com",
    "spotify": "https://open.spotify.com",
}

APP_ALIASES = {
    "vs code": "code", "vscode": "code", "visual studio code": "code",
    "code": "code", "chrome": "chrome", "google chrome": "chrome",
    "edge": "msedge", "microsoft edge": "msedge",
    "notepad": "notepad", "calculator": "calc", "calc": "calc",
    "file explorer": "explorer", "explorer": "explorer",
    "paint": "mspaint", "command prompt": "cmd",
    "powershell": "powershell", "task manager": "taskmgr",
}

# ===================================================================

client = genai.Client(api_key=API_KEY) if API_KEY and genai else None
recognizer = sr.Recognizer()
command_queue = queue.Queue()
speak_lock = threading.Lock()
state_lock = threading.Lock()

running = True
sleeping = False
is_speaking = False
pending_whatsapp_message = None
pending_power_action = None

# RAM-only: notes and reminders disappear when Alfred exits.
notes = []
reminders = []
conversation_history = []

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
SW_RESTORE = 9
WM_CLOSE = 0x0010


# ============================== SPEECH ==============================

def speak(message):
    """Speak a response and print it in the terminal."""
    global is_speaking
    message = str(message)
    print(f"Alfred: {message}")
    with speak_lock:
        is_speaking = True
        engine = None
        try:
            engine = pyttsx3.init()
            engine.setProperty("rate", 175)
            engine.setProperty("volume", 1.0)
            engine.say(message)
            engine.runAndWait()
        except Exception as exc:
            print(f"[Speech error] {exc}")
        finally:
            if engine:
                try:
                    engine.stop()
                except Exception:
                    pass
            is_speaking = False


def record_audio():
    """Record one utterance; return None if no speech starts within 10 seconds."""
    chunk_samples = int(SAMPLE_RATE * CHUNK_DURATION)
    max_chunks = int(MAX_RECORD_SECONDS / CHUNK_DURATION)
    frames = []
    started = False
    silent_chunks = 0
    idle_chunks = 0

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16") as stream:
        while running:
            data, _overflowed = stream.read(chunk_samples)
            volume = float(np.abs(data).mean())

            if not started:
                idle_chunks += 1
                if volume > SILENCE_THRESHOLD:
                    started = True
                    frames.append(data.copy())
                elif idle_chunks >= MAX_IDLE_CHUNKS:
                    return None
            else:
                frames.append(data.copy())
                if volume < SILENCE_THRESHOLD:
                    silent_chunks += 1
                else:
                    silent_chunks = 0
                if silent_chunks >= MAX_SILENCE_CHUNKS or len(frames) >= max_chunks:
                    break

    if not frames:
        return None

    audio_np = np.concatenate(frames, axis=0)
    wav_buffer = io.BytesIO()
    with wave.open(wav_buffer, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(audio_np.tobytes())
    return sr.AudioData(wav_buffer.getvalue(), SAMPLE_RATE, 2)


def listen_loop():
    """Background microphone loop. Google speech recognition requires internet."""
    global running
    while running:
        try:
            if is_speaking:
                time.sleep(0.15)
                continue

            audio = record_audio()
    
            if audio is None or not running:
                continue
            text = recognizer.recognize_google(audio, language="en-IN").strip()
            if text:
                print(f"You: {text}")
                command_queue.put(text)
        except sr.UnknownValueError:
            continue
        except sr.RequestError as exc:
            print(f"[Speech recognition/network error] {exc}")
            time.sleep(2)
        except Exception as exc:
            print(f"[Microphone error] {exc}")
            time.sleep(2)


# =============================== GEMINI =============================

def ask_gemini(prompt):
    """Ask Gemini with short conversation context. API key is optional."""
    global conversation_history
    if not client:
        return ("Gemini is not configured. Built-in commands still work. "
                "Add a Gemini API key to enable open-ended AI conversations.")

    conversation_history.append({"role": "user", "text": prompt})
    conversation_history = conversation_history[-8:]
    history = "\n".join(f"{x['role'].upper()}: {x['text']}" for x in conversation_history)
    prompt_text = (
        "You are Alfred, a helpful Windows voice assistant. Answer in one to three "
        "short sentences suitable for speech. Never claim you performed a computer "
        "action unless the program actually performed it.\n" + history
    )

    for model in MODELS:
        try:
            response = client.models.generate_content(model=model, contents=prompt_text)
            answer = (response.text or "").strip()
            if answer:
                conversation_history.append({"role": "assistant", "text": answer})
                conversation_history = conversation_history[-8:]
                return answer.replace("*", "")
        except Exception as exc:
            print(f"[{model} failed] {exc}")
    return "I could not connect to Gemini. Check your internet connection or API quota."


# ========================== WINDOWS APP CONTROL =====================

def find_window(app_name):
    target = app_name.lower().strip()
    aliases = {
        "vs code": "visual studio code", "vscode": "visual studio code",
        "code": "visual studio code", "chrome": "google chrome",
        "browser": "google chrome", "edge": "microsoft edge",
    }
    target = aliases.get(target, target)
    matches = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def callback(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, title, length + 1)
                if target in title.value.lower():
                    matches.append(hwnd)
                    return False
        return True

    user32.EnumWindows(callback, 0)
    return matches[0] if matches else None


def switch_to_app(app_name):
    hwnd = find_window(app_name)
    if not hwnd:
        speak(f"I could not find {app_name} open.")
        return
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        foreground = user32.GetForegroundWindow()
        foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        attached = foreground_thread != target_thread
        if attached:
            user32.AttachThreadInput(foreground_thread, target_thread, True)
        user32.SetForegroundWindow(hwnd)
        if attached:
            user32.AttachThreadInput(foreground_thread, target_thread, False)
        speak(f"Switched to {app_name}.")
    except Exception as exc:
        print(f"[Window switch error] {exc}")
        speak(f"Could not switch to {app_name}.")


def launch_app(app_name):
    """Launch common Windows apps by command; use switch if already open."""
    key = app_name.lower().strip()
    command = APP_ALIASES.get(key)
    if not command:
        speak(f"I do not have a launch shortcut for {app_name}.")
        return
    try:
        subprocess.Popen(command, shell=True)
        speak(f"Opening {app_name}.")
    except Exception as exc:
        print(f"[App launch error] {exc}")
        speak(f"I could not open {app_name}.")


def close_app(app_name=None):
    if not app_name:
        pyautogui.hotkey("alt", "f4")
        speak("Closed the active window.")
        return
    hwnd = find_window(app_name)
    if hwnd:
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        speak(f"Closing {app_name}.")
    else:
        speak(f"I could not find {app_name} open.")


# ========================= WEB / YOUTUBE ===========================

def play_youtube(query):
    """Open YouTube search results. User selects a result to play."""
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote(query)
    webbrowser.open(url)


def open_website(site_query):
    site = site_query.lower().strip()
    if site in WEBSITES:
        url = WEBSITES[site]
    elif "." in site:
        url = site if site.startswith(("http://", "https://")) else "https://" + site
    else:
        url = f"https://www.{site.replace(' ', '')}.com"
    webbrowser.open(url)
    speak(f"Opening {site_query}.")


def web_search(query):
    url = "https://www.google.com/search?q=" + urllib.parse.quote(query)
    webbrowser.open(url)
    speak(f"Searching Google for {query}.")


# ============================== WHATSAPP ============================

def whatsapp_call(contact_name):
    name = contact_name.lower().strip()
    if name not in CONTACTS:
        webbrowser.open("https://web.whatsapp.com")
        speak(f"I could not find {name} in your saved contacts. WhatsApp is open.")
        return
    phone = CONTACTS[name]
    webbrowser.open(f"https://wa.me/{phone}")
    speak(f"Opened the WhatsApp chat for {name}. Start the call manually in WhatsApp.")


def whatsapp_message(contact_name, message_text):
    """Prepare a WhatsApp message; user must explicitly confirm before Enter is sent."""
    global pending_whatsapp_message
    name = contact_name.lower().strip()
    if name not in CONTACTS:
        speak(f"I could not find {name} in your saved contacts.")
        return
    pending_whatsapp_message = {"name": name, "text": message_text}
    url = f"https://wa.me/{CONTACTS[name]}?text=" + urllib.parse.quote(message_text)
    webbrowser.open(url)
    speak(f"Message prepared for {name}. Check the WhatsApp window, then say confirm send. Or say cancel message.")


def confirm_whatsapp_send():
    global pending_whatsapp_message
    if not pending_whatsapp_message:
        speak("There is no message waiting for confirmation.")
        return
    # WhatsApp must be the active window and its message box must be ready.
    # User confirmation is required; if focus is wrong, this may affect the active app.
    time.sleep(1)
    pyautogui.press("enter")
    speak(f"Send key pressed for the prepared message to {pending_whatsapp_message['name']}.")
    pending_whatsapp_message = None


# ============================ CALCULATOR ============================

_ALLOWED_BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
}
_ALLOWED_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def safe_calculate(expression):
    """Evaluate basic arithmetic without eval() or arbitrary code execution."""
    tree = ast.parse(expression, mode="eval")

    def visit(node):
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _ALLOWED_BINOPS:
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 8:
                raise ValueError("Exponent too large")
            return _ALLOWED_BINOPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _ALLOWED_UNARY:
            return _ALLOWED_UNARY[type(node.op)](visit(node.operand))
        raise ValueError("Only basic arithmetic is supported")

    result = visit(tree)
    if not math.isfinite(float(result)):
        raise ValueError("Result is not finite")
    return result


# ========================== SYSTEM UTILITIES ========================

def get_battery_status():
    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
            ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
            ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong),
        ]
    status = SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        speak("I could not read the battery status.")
        return
    percent = status.BatteryLifePercent
    if percent == 255:
        speak("Battery percentage is unavailable.")
    else:
        plugged = "plugged in" if status.ACLineStatus == 1 else "not plugged in"
        speak(f"Battery is at {percent} percent and the laptop is {plugged}.")


def take_screenshot():
    folder = os.path.join(os.path.expanduser("~"), "Pictures", "Alfred")
    os.makedirs(folder, exist_ok=True)
    filename = "screenshot_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S") + ".png"
    path = os.path.join(folder, filename)
    pyautogui.screenshot().save(path)
    speak("Screenshot saved in Pictures, Alfred folder.")


def add_note(text):
    notes.append(text.strip())
    speak("Note saved in memory. It will be cleared when Alfred closes.")


def read_notes():
    if not notes:
        speak("You have no notes in this session.")
    else:
        speak("Your notes are: " + ". ".join(
            f"Note {i + 1}: {note}" for i, note in enumerate(notes[-10:])
        ))


def add_reminder(reminder_text, seconds):
    when = dt.datetime.now() + dt.timedelta(seconds=seconds)
    with state_lock:
        reminders.append({"text": reminder_text, "when": when})
    speak(f"Reminder set for {when.strftime('%I:%M %p')}.")


def reminder_loop():
    while running:
        now = dt.datetime.now()
        with state_lock:
            due = [item for item in reminders if item["when"] <= now]
            for item in due:
                reminders.remove(item)
        for item in due:
            speak("Reminder: " + item["text"])
        time.sleep(2)


def request_power_action(action):
    global pending_power_action
    pending_power_action = action
    speak(f"Say confirm {action} to proceed, or cancel power action.")


def perform_power_action():
    global pending_power_action
    action = pending_power_action
    pending_power_action = None
    if action == "shutdown":
        os.system("shutdown /s /t 5")
    elif action == "restart":
        os.system("shutdown /r /t 5")


# ============================ COMMANDS ==============================

def handle_command(raw_text):
    global running, sleeping, pending_whatsapp_message, pending_power_action
    cmd = raw_text.lower().strip()
    if not cmd:
        return

    # Exit Alfred only; this does not shut down Windows.
    if cmd in ("exit", "quit", "goodbye", "shutdown alfred"):
        speak("Shutting down Alfred. Goodbye.")
        running = False
        return

    if cmd in ("cancel", "cancel message", "cancel power action"):
        if pending_whatsapp_message:
            pending_whatsapp_message = None
            speak("Message cancelled.")
        elif pending_power_action:
            pending_power_action = None
            speak("Power action cancelled.")
        else:
            speak("There is nothing to cancel.")
        return

    if cmd in ("confirm send", "confirm message"):
        confirm_whatsapp_send()
        return

    if cmd in ("confirm shutdown", "confirm restart"):
        expected = cmd.replace("confirm ", "")
        if pending_power_action == expected:
            perform_power_action()
        else:
            speak(f"No {expected} action is waiting for confirmation.")
        return

    # Sleep mode: only wake phrases are accepted.
    if sleeping:
        if cmd in ("start", "wake up", "alfred start", "start alfred", "wake up alfred"):
            sleeping = False
            speak("I am back online. How can I help?")
        return

    if cmd in ("stop", "alfred stop", "sleep", "go to sleep"):
        sleeping = True
        speak("Going to sleep. Say Alfred start when you need me.")
        return

    # Wake word filtering.
    if REQUIRE_WAKE_WORD:
        if WAKE_WORD not in cmd:
            return
        cmd = cmd.replace(WAKE_WORD, "", 1).strip()
        if not cmd:
            speak("Yes, I am listening.")
            return
    elif cmd.startswith(WAKE_WORD):
        cmd = cmd[len(WAKE_WORD):].strip()
        if not cmd:
            speak("Yes, I am listening.")
            return

    # Date and time.
    if any(x in cmd for x in ("what time", "current time", "tell me the time")):
        speak("The time is " + dt.datetime.now().strftime("%I:%M %p"))
        return
    if any(x in cmd for x in ("what date", "today's date", "today date", "what day")):
        speak("Today is " + dt.datetime.now().strftime("%A, %B %d, %Y"))
        return

    # Calculator examples: "Alfred calculate 25 times 4".
    # Calculator
    if cmd.startswith(("calculate ", "compute ")):
        expression = re.sub(r"^(calculate|compute)\s+", "", cmd)

        for word, symbol in {
            "multiplied by": "*",
            "divided by": "/",
            "plus": "+",
            "minus": "-",
            "times": "*",
            "over": "/",
            "mod": "%"
        }.items():
            expression = expression.replace(word, symbol)

        try:
            speak(f"The answer is {safe_calculate(expression)}.")
        except Exception as exc:
            print(f"Calculator error: {exc}")
            speak("Sorry, I could not calculate that.")

        return

    # Notes.
    if cmd.startswith(("take a note ", "note ", "remember this ")):
        note_text = re.sub(r"^(take a note|note|remember this)\s+", "", cmd)
        if note_text:
            add_note(note_text)
        return
    if cmd in ("read my notes", "show my notes", "read notes"):
        read_notes()
        return
    if cmd in ("clear my notes", "delete my notes"):
        notes.clear()
        speak("Session notes cleared.")
        return

    # Reminder example: "Alfred remind me in 10 minutes to take a break".
    match = re.match(
        r"^remind me in (\d+) (second|seconds|minute|minutes|hour|hours) to (.+)$",
        cmd,
    )
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        reminder_text = match.group(3)
        multiplier = 1 if "second" in unit else 60 if "minute" in unit else 3600
        add_reminder(reminder_text, amount * multiplier)
        return

    if "battery" in cmd:
        get_battery_status()
        return
    if "screenshot" in cmd or "take a screen shot" in cmd:
        take_screenshot()
        return
    if cmd in ("lock computer", "lock my laptop", "lock windows", "lock screen"):
        speak("Locking Windows.")
        user32.LockWorkStation()
        return

    # Media and browser controls.
    if any(x in cmd for x in ("stop song", "stop music", "pause song", "pause music", "pause", "resume", "play pause")):
        pyautogui.press("playpause")
        speak("Done.")
        return
    if "close tab" in cmd:
        pyautogui.hotkey("ctrl", "w")
        speak("Tab closed.")
        return
    if "new tab" in cmd or "open new tab" in cmd:
        pyautogui.hotkey("ctrl", "t")
        speak("New tab opened.")
        return
    if "mute" in cmd:
        pyautogui.press("volumemute")
        speak("Muted.")
        return
    if "volume up" in cmd or "increase volume" in cmd:
        for _ in range(5):
            pyautogui.press("volumeup")
        speak("Volume increased.")
        return
    if "volume down" in cmd or "decrease volume" in cmd:
        for _ in range(5):
            pyautogui.press("volumedown")
        speak("Volume decreased.")
        return

    # Switch to an already-open app.
    for prefix in ("back to ", "switch to ", "go to "):
        if cmd.startswith(prefix):
            app = cmd[len(prefix):].strip()
            if app:
                switch_to_app(app)
                return
    if cmd in ("back", "go back", "previous app"):
        pyautogui.hotkey("alt", "tab")
        speak("Switched back.")
        return

    # Close app.
    if cmd in ("close app", "close window", "close this", "close this app"):
        close_app()
        return
    if cmd.startswith("close "):
        close_app(cmd[6:].strip())
        return

    # YouTube search.
    if cmd.startswith("play "):
        song = cmd[5:].replace(" on youtube", "").strip()
        if song:
            speak(f"Searching YouTube for {song}.")
            play_youtube(song)
            return

    # WhatsApp message and call shortcuts.
    message_match = re.match(
        r"^(?:send message to|message|text)\s+([a-zA-Z0-9_]+)\s+(.+)$", cmd
    )
    if message_match:
        whatsapp_message(message_match.group(1), message_match.group(2))
        return
    if cmd.startswith("call "):
        contact = cmd[5:].replace(" on whatsapp", "").strip()
        whatsapp_call(contact)
        return

    # Search web.
    for prefix in ("search the web for ", "search for ", "google ", "search "):
        if cmd.startswith(prefix):
            query = cmd[len(prefix):].strip()
            if query:
                web_search(query)
                return

    # Open website or local app.
    if cmd.startswith("open "):
        target = cmd[5:].strip()
        if target.lower() in APP_ALIASES:
            launch_app(target)
        else:
            open_website(target)
        return

    # Windows power actions require confirmation.
    if cmd in ("shutdown computer", "shut down computer", "turn off laptop"):
        request_power_action("shutdown")
        return
    if cmd in ("restart computer", "restart laptop"):
        request_power_action("restart")
        return

    # Fallback to Gemini.
    speak(ask_gemini(cmd))


# =============================== START ==============================

def main():
    global running
    pyautogui.FAILSAFE = True
    speak("Alfred is online. Say Alfred followed by a command.")

    if not client:
        print("[Info] No Gemini API key configured. Built-in commands work; AI chat needs a key.")

    listener = threading.Thread(target=listen_loop, daemon=True)
    reminder_worker = threading.Thread(target=reminder_loop, daemon=True)
    listener.start()
    reminder_worker.start()

    try:
        while running:
            try:
                command = command_queue.get(timeout=0.5)
                handle_command(command)
            except queue.Empty:
                continue
    except KeyboardInterrupt:
        print("\nAlfred stopped manually.")
    finally:
        running = False
        print("Alfred has stopped.")


if __name__ == "__main__":
    main()