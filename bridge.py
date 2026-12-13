import os
import sys
import json
import time
import queue
import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import websocket
import lark_oapi as lark
from lark_oapi.api.im.v1 import *
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(threadName)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(os.path.join(os.path.dirname(__file__), "bridge.log"), encoding="utf-8")
    ]
)
logging.getLogger().handlers[0].setLevel(logging.WARNING)

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
try:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = json.load(f)
except Exception as e:
    logging.error(f"Failed to load config from {CONFIG_PATH}: {e}")
    sys.exit(1)

APP_ID = config.get("app_id")
APP_SECRET = config.get("app_secret")
CDP_HOST = config.get("cdp_host", "127.0.0.1")
CDP_PORT = config.get("cdp_port", 7800)
POLL_MS = config.get("poll_ms", 1500)
MAX_WAIT_S = config.get("max_wait_s", 300)
MAX_TEXT_LEN = config.get("max_text_len", 50000)

executor = ThreadPoolExecutor(max_workers=5)

# ─── CDP Client ───────────────────────────────────────────

class CDPClient:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.ws = None
        self.pending = {}
        self.contexts = []
        self._msg_id = 0
        self._lock = threading.Lock()
        self._listener = None
        self._connected = False

    def _discover_ws_url(self):
        import urllib.request
        url = f"http://{self.host}:{self.port}/json"
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                targets = json.loads(r.read())
            page = next((t for t in targets if t.get("type") == "page"), None)
            if not page or not page.get("webSocketDebuggerUrl"):
                raise RuntimeError("No page target found in CDP targets")
            return page["webSocketDebuggerUrl"]
        except Exception as e:
            raise RuntimeError(f"CDP discovery failed: {e}")

    def connect(self):
        self.close()
        ws_url = self._discover_ws_url()
        self.ws = websocket.WebSocket()
        self.ws.connect(ws_url, timeout=10)
        self.ws.sock.settimeout(None)
        self._connected = True

        self._listener = threading.Thread(target=self._listen, daemon=True)
        self._listener.start()

        self._next_id()
        self._send_raw({"id": self._msg_id, "method": "Runtime.enable"})
        time.sleep(0.5)
        logging.info(f"CDP connected to {ws_url}")

    def close(self):
        self._connected = False
        if self.ws:
            try:
                self.ws.close()
            except:
                pass
            self.ws = None
        self.pending.clear()
        self.contexts.clear()

    def _next_id(self):
        with self._lock:
            self._msg_id += 1
            return self._msg_id

    def _send_raw(self, data):
        if not self.ws:
            raise RuntimeError("CDP not connected")
        self.ws.send(json.dumps(data))

    def _listen(self):
        logging.info("CDP listener started")
        while self._connected and self.ws:
            try:
                raw = self.ws.recv()
                if not raw:
                    logging.warning("CDP recv empty, connection closed")
                    break
                msg = json.loads(raw)
                mid = msg.get("id")
                if mid and mid in self.pending:
                    p = self.pending.pop(mid)
                    if "error" in msg:
                        p["error"] = msg["error"]
                    else:
                        p["result"] = msg.get("result")
                    p["event"].set()
                method = msg.get("method")
                if method == "Runtime.executionContextCreated":
                    self.contexts.append(msg["params"]["context"])
                elif method == "Runtime.executionContextDestroyed":
                    eid = msg["params"]["executionContextId"]
                    self.contexts = [c for c in self.contexts if c["id"] != eid]
                elif method == "Runtime.executionContextsCleared":
                    self.contexts.clear()
            except websocket.WebSocketTimeoutException:
                continue
            except websocket.WebSocketConnectionClosedException:
                logging.warning("CDP connection closed")
                break
            except Exception as e:
                if self._connected:
                    logging.warning(f"CDP listen error: {e}")
                break
        self._connected = False
        logging.warning("CDP listener exited")

    def call(self, method, params=None, timeout=15):
        if not self._connected:
            raise RuntimeError("CDP not connected")
        mid = self._next_id()
        event = threading.Event()
        entry = {"event": event, "result": None, "error": None}
        self.pending[mid] = entry
        payload = {"id": mid, "method": method}
        if params:
            payload["params"] = params
        self._send_raw(payload)
        if not event.wait(timeout):
            self.pending.pop(mid, None)
            raise TimeoutError(f"CDP call {method} timed out after {timeout}s")
        if entry["error"]:
            raise RuntimeError(f"CDP error: {entry['error']}")
        return entry["result"]

    def evaluate(self, expression, timeout=15):
        for ctx in self.contexts:
            try:
                r = self.call("Runtime.evaluate", {
                    "expression": expression,
                    "returnByValue": True,
                    "awaitPromise": True,
                    "contextId": ctx["id"]
                }, timeout=timeout)
                if r and r.get("result", {}).get("value") is not None:
                    return r["result"]["value"]
            except:
                continue
        try:
            r = self.call("Runtime.evaluate", {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True
            }, timeout=timeout)
            if r and r.get("exceptionDetails"):
                logging.error(f"CDP exception: {r['exceptionDetails']}")
            if r and r.get("result", {}).get("value") is not None:
                return r["result"]["value"]
        except Exception as e:
            logging.error(f"CDP evaluate error: {e}")
        return None

    def send_raw_text(self, text):
        self.call("Input.insertText", {"text": text})

    def send_raw_enter(self):
        self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
        self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})

    @property
    def connected(self):
        return self._connected and self.ws and self.ws.connected


# ─── Antigravity DOM Commands ─────────────────────────────

CAPTURE_CHAT_JS = """(async () => {
    const cancelBtn = document.querySelector('[data-tooltip-id="input-send-button-cancel-tooltip"]');
    const busy = !!(cancelBtn && cancelBtn.offsetParent !== null);

    const modelBtn = document.querySelector('[aria-label^="Select model"]');
    const model = modelBtn
      ? modelBtn.getAttribute('aria-label').replace('Select model, current: ', '')
      : 'Unknown';

    const area = document.querySelector('.scrollbar-hide.overflow-y-auto');
    if (!area) return { messages: [], busy, model };

    const turnEls = [];
    function findTurns(el) {
      if (el.className && typeof el.className === 'string' && el.className.includes('flex items-start')) {
        turnEls.push(el);
      } else {
        for (const c of el.children) findTurns(c);
      }
    }
    findTurns(area);
    
    function extractText(el) {
        if (el.nodeType === 3) return el.textContent;
        if (el.nodeType !== 1) return '';
        if (el.tagName === 'STYLE' || el.tagName === 'SCRIPT' || el.tagName === 'SVG' || el.tagName === 'BUTTON') return '';
        
        let text = '';
        
        if (el.tagName === 'LI') {
            if (el.parentNode && el.parentNode.tagName === 'OL') {
                let index = Array.from(el.parentNode.children).indexOf(el) + 1;
                text += index + '. ';
            } else {
                text += '- ';
            }
            for (let child of el.childNodes) text += extractText(child);
            return text + '\\n';
        }
        if (el.tagName === 'STRONG' || el.tagName === 'B') {
            for (let child of el.childNodes) text += extractText(child);
            return '**' + text + '**';
        }
        if (el.tagName === 'EM' || el.tagName === 'I') {
            for (let child of el.childNodes) text += extractText(child);
            return '*' + text + '*';
        }
        if (el.tagName === 'CODE') {
            for (let child of el.childNodes) text += extractText(child);
            return '`' + text + '`';
        }
        if (el.tagName === 'PRE') {
            for (let child of el.childNodes) text += extractText(child);
            return '```\\n' + text + '\\n```\\n';
        }
        if (['P', 'DIV', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6'].includes(el.tagName)) {
            for (let child of el.childNodes) text += extractText(child);
            return text + '\\n';
        }
        for (let child of el.childNodes) text += extractText(child);
        return text;
    }

    const messages = [];
    for (const el of turnEls.slice(-5)) {
      const container = el.children[0];
      if (!container) continue;
      const userEl = container.children[0];
      const aiEl = container.children[1];
      if (userEl) {
        let txt = extractText(userEl).trim();
        const lf = String.fromCharCode(10);
        const lines = txt.split(lf);
        const lastLine = lines[lines.length - 1];
        if (lines.length > 1 && lastLine.includes(':') && lastLine.length <= 5) {
          lines.pop();
        }
        txt = lines.join(lf).trim();
        if (txt) messages.push({ role: 'user', text: txt.slice(0, TEXT_LEN) });
      }
      if (aiEl) {
        let txt = extractText(aiEl).trim();
        txt = txt.replace(/\\n{3,}/g, '\\n\\n'); // Clean up excessive newlines
        txt = txt.replace(/(?:\\n)+\\d{1,2}:\\d{2}(?:\\n)*$/, ''); // Strip trailing timestamp like 21:23
        txt = txt.replace(/运行了\\d+秒(?:\\n)*/g, ''); // Strip tool execution time
        if (txt) messages.push({ role: 'assistant', text: txt.slice(0, TEXT_LEN) });
      }
    }
    return { messages, busy, model };
})()""".replace("TEXT_LEN", str(MAX_TEXT_LEN))

FOCUS_EDITOR_JS = """(async () => {
    const cancel = document.querySelector('[data-tooltip-id="input-send-button-cancel-tooltip"]');
    if (cancel && cancel.offsetParent !== null) return { ok:false, reason:'busy' };

    const editor = [...document.querySelectorAll('[contenteditable="true"]')]
      .filter(el => el.offsetParent !== null).at(-1);
    if (!editor) return { ok:false, error:'no_editor' };

    editor.focus();
    document.execCommand?.('selectAll', false, null);
    document.execCommand?.('delete', false, null);
    return { ok:true };
})()"""

STOP_GEN_JS = """(() => {
    const btn = document.querySelector('[data-tooltip-id="input-send-button-cancel-tooltip"]');
    if (btn && btn.offsetParent !== null) { btn.click(); return { ok:true }; }
    return { ok:false };
})()"""


def capture_chat(cdp):
    return cdp.evaluate(CAPTURE_CHAT_JS)

def send_msg(cdp, text):
    # First, focus the editor and clear it
    res = cdp.evaluate(FOCUS_EDITOR_JS)
    if not res or not res.get("ok"):
        return res
    
    # Use native CDP to simulate real user typing
    cdp.send_raw_text(text)
    time.sleep(0.1)
    
    # Use native CDP to press Enter
    cdp.send_raw_enter()
    return {"ok": True, "method": "raw_cdp"}

def stop_gen(cdp):
    return cdp.evaluate(STOP_GEN_JS)


# ─── Global AI Response Observer ─────────────────────────

last_feishu_message_id = None
last_feishu_message_lock = threading.Lock()

def set_last_message_id(msg_id):
    global last_feishu_message_id
    with last_feishu_message_lock:
        last_feishu_message_id = msg_id

def get_last_message_id():
    with last_feishu_message_lock:
        return last_feishu_message_id

def global_chat_observer(cdp, lark_client):
    sent_texts = set()
    idle_since = None
    IDLE_CONFIRM_S = 3
    
    logging.info("Global chat observer started")
    
    # Initialize sent_texts with current messages on screen to avoid resending old history
    try:
        if cdp.connected:
            data = capture_chat(cdp)
            if data and data.get("messages"):
                for m in data["messages"]:
                    if m["role"] == "assistant":
                        sent_texts.add(m["text"])
    except Exception:
        pass

    while True:
        time.sleep(POLL_MS / 1000.0)
        if not cdp.connected:
            continue
            
        try:
            data = capture_chat(cdp)
            if not data or not data.get("messages"):
                continue
                
            busy = data["busy"]
            
            if not busy:
                if idle_since is None:
                    idle_since = time.time()
                elif time.time() - idle_since >= IDLE_CONFIRM_S:
                    # Collect all assistant messages from screen
                    for m in reversed(data["messages"]):
                        if m["role"] == "assistant" and m["text"] not in sent_texts:
                            msg_id = get_last_message_id()
                            if msg_id:
                                send_feishu_reply_long(lark_client, msg_id, m["text"])
                                logging.info(f"Observer forwarded new reply ({len(m['text'])} chars)")
                                sent_texts.add(m["text"])
            else:
                idle_since = None
        except Exception as e:
            logging.error(f"Observer error: {e}")


# ─── Feishu Reply ─────────────────────────────────────────

def send_feishu_reply(lark_client, message_id, content_text):
    card = {
        "schema": "2.0",
        "config": {"update_multi": True},
        "body": {
            "elements": [{"tag": "markdown", "content": content_text}]
        }
    }
    try:
        request = ReplyMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(json.dumps(card, ensure_ascii=False))
                .build()) \
            .build()
        response = lark_client.im.v1.message.reply(request)
        if not response.success():
            logging.error(f"Feishu reply failed: {response.code} {response.msg}")
        else:
            logging.info(f"Replied to {message_id} ({len(content_text)} chars)")
    except Exception as e:
        logging.error(f"Error sending reply: {e}")


def send_feishu_reply_long(lark_client, message_id, content_text, chunk_size=4000):
    if len(content_text) <= chunk_size:
        send_feishu_reply(lark_client, message_id, content_text)
        return
    chunks = []
    while content_text:
        if len(content_text) <= chunk_size:
            chunks.append(content_text)
            break
        cut = content_text.rfind("\n", 0, chunk_size)
        if cut < chunk_size // 2:
            cut = chunk_size
        chunks.append(content_text[:cut])
        content_text = content_text[cut:].lstrip("\n")
    for i, chunk in enumerate(chunks):
        send_feishu_reply(lark_client, message_id, chunk)
        if i < len(chunks) - 1:
            time.sleep(0.2)


# ─── Message Handler ─────────────────────────────────────

cdp_client = CDPClient(CDP_HOST, CDP_PORT)
lark_client = lark.Client.builder() \
    .app_id(APP_ID) \
    .app_secret(APP_SECRET) \
    .build()


def try_reconnect():
    for i in range(3):
        try:
            cdp_client.connect()
            logging.info(f"CDP reconnected on attempt {i+1}")
            return True
        except Exception as e:
            logging.warning(f"Reconnect attempt {i+1} failed: {e}")
            time.sleep(2)
    return False


def process_message(message_id, prompt_text):
    logging.info(f"Processing: {prompt_text[:80]}...")
    set_last_message_id(message_id)

    if not cdp_client.connected:
        logging.warning("CDP disconnected, attempting reconnect...")
        if not try_reconnect():
            send_feishu_reply(lark_client, message_id, "\u26a0\ufe0f 桌面 Antigravity 离线，请检查是否已启动")
            return

    try:
        # Wait a short moment to let any native sync or testing harness inject the message first
        time.sleep(2)
        
        # Pre-check: if the message is already in the UI (e.g. from native sync), skip it
        cur = capture_chat(cdp_client)
        if cur and cur.get("messages"):
            last_usr = next((m["text"] for m in reversed(cur["messages"]) if m["role"] == "user"), None)
            if last_usr and last_usr.strip() == prompt_text.strip():
                logging.info("Message already exists in UI. Skipping redundant submission.")
                return

        result = send_msg(cdp_client, prompt_text)
        if result and result.get("reason") == "busy":
            logging.info("Antigravity busy, waiting for idle...")
            deadline = time.time() + 60
            while time.time() < deadline:
                time.sleep(2)
                cur = capture_chat(cdp_client)
                if cur and not cur.get("busy"):
                    # Double check if the message appeared while we were waiting
                    last_usr = next((m["text"] for m in reversed(cur["messages"]) if m["role"] == "user"), None)
                    if last_usr and last_usr.strip() == prompt_text.strip():
                        logging.info("Message already exists in UI after waiting. Skipping.")
                        return

                    result = send_msg(cdp_client, prompt_text)
                    if not result or result.get("reason") != "busy":
                        break
            else:
                send_feishu_reply(lark_client, message_id, "AI 长时间忙碌，请稍后再试")
                return
        if result and not result.get("ok"):
            send_feishu_reply(lark_client, message_id, f"发送失败: {result}")
            return

        logging.info("Message sent to web UI. Observer will handle the reply.")

    except RuntimeError as e:
        logging.error(f"CDP error: {e}")
        send_feishu_reply(lark_client, message_id, f"\u26a0\ufe0f 连接异常: {e}")
        try:
            cdp_client.connect()
        except:
            pass
    except Exception as e:
        logging.error(f"Error: {e}")
        send_feishu_reply(lark_client, message_id, f"\u26a0\ufe0f 处理异常: {e}")


def do_p2_im_message_receive_v1(data: P2ImMessageReceiveV1):
    msg_type = data.event.message.message_type
    if msg_type != "text":
        logging.info(f"Ignored non-text message: {msg_type}")
        return

    try:
        content = json.loads(data.event.message.content)
        prompt = content.get("text", "").strip()
    except Exception as e:
        logging.error(f"Parse error: {e}")
        return

    if not prompt:
        return

    message_id = data.event.message.message_id
    executor.submit(process_message, message_id, prompt)


# ─── Self-Test ────────────────────────────────────────────

def self_test():
    logging.info("--- Self-Test Mode ---")
    logging.info("Connecting to Antigravity via CDP...")

    try:
        cdp_client.connect()
    except Exception as e:
        logging.error(f"[FAIL] Cannot connect to CDP: {e}")
        return False

    logging.info("CDP connected. Sending test message...")
    test_prompt = "hello, this is a self-test, please reply 'cdp-ok'"
    result = send_msg(cdp_client, test_prompt)
    if result and result.get("reason") == "busy":
        logging.warning("[WARN] Antigravity is busy, stopping generation first...")
        stop_gen(cdp_client)
        time.sleep(2)
        result = send_msg(cdp_client, test_prompt)

    logging.info(f"Send result: {result}")
    logging.info("Waiting for response (max 120s)...")

    before = capture_chat(cdp_client)
    last_ai = ""
    if before and before["messages"]:
        for m in reversed(before["messages"]):
            if m["role"] == "assistant":
                last_ai = m["text"]
                break

    deadline = time.time() + 120
    ai_text = None
    while time.time() < deadline:
        time.sleep(1.5)
        data = capture_chat(cdp_client)
        if not data or not data.get("messages"):
            continue
        if data["busy"]:
            continue
        for m in reversed(data["messages"]):
            if m["role"] == "assistant" and m["text"] != last_ai:
                ai_text = m["text"]
                break
        if ai_text:
            break

    if ai_text is None:
        logging.error("[FAIL] No AI response within 120s")
        return False

    logging.info(f"AI Response:\n{ai_text}")
    if "cdp-ok" in ai_text.lower() or "ok" in ai_text.lower():
        logging.info("[SUCCESS] Self-test passed")
        return True
    else:
        logging.warning(f"[WARN] Response does not contain 'cdp-ok', got: {ai_text[:100]}")
        logging.info("[PARTIAL] CDP works but unexpected response text")
        return True


# ─── Main ─────────────────────────────────────────────────

def main():
    if "--self-test" in sys.argv:
        ok = self_test()
        cdp_client.close()
        sys.exit(0 if ok else 1)

    logging.info("Connecting to Antigravity via CDP...")
    retry_count = 0
    while True:
        try:
            cdp_client.connect()
            logging.info("CDP connected")
            break
        except Exception as e:
            retry_count += 1
            logging.warning(f"CDP connection failed ({retry_count}): {e}. Retrying in 3s...")
            time.sleep(3)

    logging.info("Starting Feishu bridge...")

    observer_thread = threading.Thread(target=global_chat_observer, args=(cdp_client, lark_client), daemon=True)
    observer_thread.start()

    event_handler = lark.EventDispatcherHandler.builder("", "") \
        .register_p2_im_message_receive_v1(do_p2_im_message_receive_v1) \
        .build()

    cli = lark.ws.Client(
        app_id=APP_ID,
        app_secret=APP_SECRET,
        event_handler=event_handler
    )

    try:
        cli.start()
    except KeyboardInterrupt:
        logging.info("Stopping bridge...")
    except Exception as e:
        logging.error(f"WebSocket client error: {e}")
    finally:
        cdp_client.close()


if __name__ == "__main__":
    main()
