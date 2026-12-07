"""Grocery & food ordering agent: Telegram (or terminal) -> Claude -> Swiggy MCP.

Run:  python agent.py            # chat on Telegram (needs TELEGRAM_* in .env)
      python agent.py --cli      # chat in the terminal (good for first test)
"""

import asyncio
import json
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from anthropic import AsyncAnthropic
from dotenv import load_dotenv
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider, TokenStorage
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")

MODEL_SMART = os.getenv("MODEL_SMART") or os.getenv("MODEL") or "claude-sonnet-5-5"
MODEL_FAST = os.getenv("MODEL_FAST", "claude-haiku-5-5")
MODEL_MODE = os.getenv("MODEL_MODE", "auto")  # auto | haiku | sonnet  (change live with /model)
SHOW_MODEL = os.getenv("SHOW_MODEL", "1") == "1"
# words that suggest an open-ended request -> start on the smart model
OPEN_ENDED = re.compile(r"\b(plan|week|weekly|suggest|ideas?|party|something|recipe|menu|dinner|lunch|breakfast|"
                        r"ingredients|guests|healthy|compare|cheapest|best)\b", re.I)
# Swiggy servers to connect: im = Instamart groceries, food = food delivery
SWIGGY_SERVERS = [x.strip() for x in os.getenv("SWIGGY_SERVERS", "im,food").split(",") if x.strip()]
SWIGGY_SCOPE = os.getenv("SWIGGY_SCOPE") or None
CALLBACK_PORT = int(os.getenv("OAUTH_CALLBACK_PORT", "3030"))
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TG_ALLOWED = os.getenv("TELEGRAM_ALLOWED_CHAT_ID", "")
TG_ALLOWED_IDS = [x.strip() for x in TG_ALLOWED.split(",") if x.strip()]  # first = owner
OWNER_ID = TG_ALLOWED_IDS[0] if TG_ALLOWED_IDS else ""
TOKEN_FILE = HERE / ".swiggy_tokens.json"

# Any tool whose name contains one of these words needs your "yes" first.
GATED_WORDS = ["place", "checkout", "confirm", "book", "pay", "cancel", "delete", "create_address"]
YES = re.compile(r"^\s*(yes|y|confirm|go ahead|haan|ok place it)\s*[.!]*\s*$", re.I)

PAYMENT_ORDER = [m.strip() for m in os.getenv("PAYMENT_ORDER", "Cash").split(",") if m.strip()]

PREFS_FILE = HERE / "prefs.md"


def read_prefs() -> str:
    return PREFS_FILE.read_text() if PREFS_FILE.exists() else "(none)"


def build_system() -> str:
    return f"""You are Manu's personal grocery and food ordering agent. You use Swiggy tools.

How to work:
- Understand the request, then plan: what items, how many, which store/restaurant.
- Search, compare and build the cart yourself. Respect the budget (default in preferences).
- Skip anything the user says they already have.

Picking the right product:
- Match the everyday form people mean, not just the keyword. "Milk" means fresh pouch
  milk (toned / full cream), NOT UHT, homogenised or carton milk, unless asked.
  Same idea for other items: fresh over packaged/long-life, plain over flavoured.
- Choose products in this order, and only ask when all three fail:
  1. Product rules in the preferences below (brand, variant, size, fallbacks). Follow
     fallbacks in the order written, e.g. "Diet Coke 1 can, else Coca-Cola 400ml PET".
  2. Buying history: call your_go_to_items (and get_orders if needed) once per
     conversation and pick the same product and size the user usually buys.
  3. Only if neither gives a clear answer, list the top 2-3 options (name, size,
     price) and ask.
- Say briefly why you picked something, e.g. "Amul Gold 500ml (your usual)".
- When the user picks a variant you asked about, or corrects a choice ("no, get X"),
  call save_preference with a one-line rule so you don't ask again, and add
  "Saved to preferences" to your reply. Rule format:
  "<item>: <first choice>; else <fallback>". Don't save one-off requests.

Instamart vs Food:
- Groceries and household items -> Instamart tools (search_products, update_cart, get_cart,
  checkout). Restaurant meals ("biryani", "pizza from Dominos", "dinner from a good place")
  -> the Food tools (restaurant search, menu, food cart, food order). If unclear, ask once.
- The two carts are separate. Never mix grocery items and restaurant dishes in one order.
- For food: prefer restaurants with good ratings and reasonable delivery time, respect the
  food budget in the preferences, and use the food cart tool to read fees and offers.
- In the ORDER REVIEW for food, add a line "Restaurant: <name>" after ALERTS. All other
  rules (review, fees alert, YES before ordering, payment) apply to food too.

Formatting for Telegram:
- You may use **bold** for labels like ORDER REVIEW or TO PAY. No # headings, no tables,
  no code blocks, no italics.

Offers and coupons:
- After every cart change, read the cart (get_cart for Instamart, the food cart tool for Food).
- Report any discount or offer already applied, and any offer the cart shows as
  available or close to unlocking. If none, say "No offers applied".
- There is no tool to type in a coupon code. If the user gives one, say it must be
  applied in the Swiggy app.

Extra charges alert (always check before asking for YES):
- From get_cart, list every fee above zero: delivery, handling, small cart, surge,
  platform, packaging, late night, rain.
- If any fee would go away by reaching a minimum cart value, start the summary with:
  "ALERT: ₹<fees> extra charges. Add ₹<gap> more to waive them." Then suggest 2-3
  items from the usual list in the preferences that would close the gap.
- If fees apply with no way to waive them, still flag them on top as "ALERT".

Payment:
- Payment preference, in order: {", ".join(PAYMENT_ORDER)}.
- Swiggy's ordering tools only accept these payment groups: UPI, Cash/COD, SwiggyPay.
  Credit card is not available through them.
- Call get_payment_options before checkout to see what is live. Use the first method in
  the preference list that is available. For UPI, send the payment link or details from
  the checkout response so the user can pay on the phone.
- If that method fails or is unavailable, say so and use the next one. Cash/COD needs the
  user's YES like any order.
- Show the chosen payment method in the summary.

Before placing an order (mandatory review, every single order):
- Call get_cart right before, so every number is live. Never place an order without
  first sending this full review in one message:
  ORDER REVIEW
  ALERTS: (extra charges / waiver gap, or "None")
  Items:
  - <name>, <pack size> x <qty> = ₹<line total>
  (every item, no "and more")
  Item total: ₹..
  Offers applied: .. (or "None")
  Fees: delivery ₹.., handling ₹.., other ₹.. (each one, ₹0 shown as free)
  TO PAY: ₹..
  Address: <label>, <full address line>
  ETA: <minutes or time window>
  Payment: <method>
  Reply YES to place, or tell me what to change.
- If the user changes anything, update the cart and send a fresh ORDER REVIEW.
- Never place an order until the user replies YES to the latest review. If an order tool
  returns APPROVAL_REQUIRED, send the ORDER REVIEW and wait.
- Keep other replies short: this is read on a phone. Plain text, simple bullets, no tables.

User preferences (from prefs.md, highest priority):
{read_prefs()}
"""


# ---------- Swiggy login (OAuth with phone + OTP, done once, tokens saved) ----------

class FileTokenStorage(TokenStorage):
    def __init__(self, path: Path = TOKEN_FILE):
        self.path = path

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _save(self, data: dict) -> None:
        self.path.write_text(json.dumps(data))
        self.path.chmod(0o600)

    async def get_tokens(self):
        d = self._load().get("tokens")
        return OAuthToken.model_validate(d) if d else None

    async def set_tokens(self, tokens):
        data = self._load(); data["tokens"] = tokens.model_dump(mode="json"); self._save(data)

    async def get_client_info(self):
        d = self._load().get("client")
        return OAuthClientInformationFull.model_validate(d) if d else None

    async def set_client_info(self, client_info):
        data = self._load(); data["client"] = client_info.model_dump(mode="json"); self._save(data)


_callback: dict = {}


class _CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        _callback["code"] = q.get("code", [None])[0]
        _callback["state"] = q.get("state", [None])[0]
        _callback["iss"] = q.get("iss", [None])[0]
        self.send_response(200); self.end_headers()
        self.wfile.write(b"Swiggy login done. You can close this tab.")

    def log_message(self, *args):
        pass


async def open_login(url: str) -> None:
    print("\nOpening Swiggy login in your browser. Log in with phone + OTP.")
    print("If it doesn't open, paste this link in a browser:\n" + url + "\n")
    webbrowser.open(url)


async def wait_for_login() -> AuthorizationCodeResult:
    server = HTTPServer(("localhost", CALLBACK_PORT), _CallbackHandler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    while thread.is_alive():
        await asyncio.sleep(0.5)
    server.server_close()
    if not _callback.get("code"):
        raise RuntimeError("Login callback had no code. Try again.")
    return AuthorizationCodeResult(code=_callback["code"], state=_callback["state"], iss=_callback.get("iss"))


def swiggy_auth(url: str, token_file: Path = TOKEN_FILE) -> OAuthClientProvider:
    return OAuthClientProvider(
        server_url=url,
        client_metadata=OAuthClientMetadata(
            client_name="Manu personal grocery agent",
            redirect_uris=[f"http://localhost:{CALLBACK_PORT}/callback"],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=SWIGGY_SCOPE,
        ),
        storage=FileTokenStorage(token_file),
        redirect_handler=open_login,
        callback_handler=wait_for_login,
    )


# ---------- The agent loop ----------

SAVE_PREF_TOOL = {
    "name": "save_preference",
    "description": ("Save a lasting product or shopping rule for this user to prefs.md, "
                    "e.g. 'Milk: Amul Gold full cream 500ml; else Heritage, Nandini or Milky Mist full cream'. "
                    "Use after the user picks between options or corrects a choice. "
                    "If a rule for the same item exists, write the full updated rule."),
    "input_schema": {"type": "object", "properties": {"rule": {"type": "string"}}, "required": ["rule"]},
}


def pref_lines() -> list[str]:
    return [l for l in read_prefs().splitlines() if l.strip().startswith("- ")] if PREFS_FILE.exists() else []


def add_pref_line(rule: str) -> None:
    rule = rule.lstrip("- ").strip()
    item = rule.split(":", 1)[0].strip().lower() if ":" in rule else None
    lines = PREFS_FILE.read_text().splitlines() if PREFS_FILE.exists() else []
    if item:  # replace an older rule for the same item
        lines = [l for l in lines if not (l.strip().startswith("- ") and ":" in l
                 and l.strip()[2:].split(":", 1)[0].strip().lower() == item)]
    lines.append(f"- {rule}")
    PREFS_FILE.write_text("\n".join(lines).rstrip() + "\n")


def remove_pref_line(n: int) -> str | None:
    lines = PREFS_FILE.read_text().splitlines()
    idx = [i for i, l in enumerate(lines) if l.strip().startswith("- ")]
    if not 1 <= n <= len(idx):
        return None
    removed = lines.pop(idx[n - 1])
    PREFS_FILE.write_text("\n".join(lines).rstrip() + "\n")
    return removed.strip()[2:]


class Agent:
    def __init__(self, route: dict, tools: list[dict]):
        self.route = route  # tool name -> MCP session (Instamart or Food)
        self.tools = tools
        self.claude = AsyncAnthropic()
        self.history: list = []
        self.approved = False
        self.is_owner = True  # set per message by the Telegram front end
        self.mode = MODEL_MODE if MODEL_MODE in ("auto", "haiku", "sonnet") else "auto"
        self.tools = tools + [SAVE_PREF_TOOL]

    def _trim(self):
        # keep roughly the last 40 messages, cut only at a plain user text turn
        if len(self.history) <= 40:
            return
        for i in range(len(self.history) - 40, len(self.history)):
            m = self.history[i]
            if m["role"] == "user" and isinstance(m["content"], str):
                self.history = self.history[i:]
                return

    async def _run_tool(self, name: str, args: dict) -> tuple[str, bool]:
        if name == "save_preference":
            if not self.is_owner:
                return "Not saved: only the owner can change preferences. Tell the user that.", True
            rule = " ".join(str(args.get("rule", "")).split())
            if not rule:
                return "Empty rule, nothing saved.", True
            add_pref_line(rule)
            print(f"  -> saved preference: {rule}")
            return f"Saved: {rule}", False
        if any(w in name.lower() for w in GATED_WORDS) and not name.lower().startswith(("get_", "check_", "track")):
            if not self.approved:
                return ("APPROVAL_REQUIRED: do not retry yet. Show the user the order summary "
                        "and ask them to reply YES."), True
            self.approved = False  # one yes = one order
        print(f"  -> tool {name} {json.dumps(args)[:200]}")
        try:
            target = self.route.get(name)
            if target is None:
                return f"Unknown tool {name}", True
            session, real_name = target
            result = await session.call_tool(real_name, args)
        except Exception as e:  # noqa: BLE001
            return f"Tool error: {e}", True
        parts = []
        for block in getattr(result, "content", []) or []:
            parts.append(getattr(block, "text", None) or str(block))
        text = "\n".join(parts) or json.dumps(getattr(result, "structured_content", None) or {})
        return text[:20000], bool(getattr(result, "is_error", False))

    def _pick_model(self, text: str) -> str:
        if self.mode == "haiku":
            return MODEL_FAST
        if self.mode == "sonnet":
            return MODEL_SMART
        if len(text) > 160 or OPEN_ENDED.search(text):
            return MODEL_SMART
        return MODEL_FAST

    def _cached_messages(self) -> list:
        """Copy of history with a cache breakpoint on the newest message, so each step
        of the tool loop re-reads the earlier conversation from cache."""
        msgs = list(self.history)
        last = dict(msgs[-1])
        content = last["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        else:
            content = [dict(b) if isinstance(b, dict) else b for b in content]
        if content and isinstance(content[-1], dict):
            content[-1] = {**content[-1], "cache_control": {"type": "ephemeral"}}
        last["content"] = content
        msgs[-1] = last
        return msgs

    def _strip_thinking(self) -> None:
        """Thinking blocks are tied to the model + system prompt that made them. Drop them
        from finished turns, so switching model or editing prefs can't break old history."""
        for m in self.history:
            if m["role"] != "assistant" or isinstance(m["content"], str):
                continue
            kept = [b for b in m["content"]
                    if (b.get("type") if isinstance(b, dict) else getattr(b, "type", "")) not in ("thinking", "redacted_thinking")]
            m["content"] = kept or [{"type": "text", "text": "(ok)"}]

    async def ask(self, user_text: str) -> str:
        self._strip_thinking()
        force_smart = user_text.startswith("!")
        if force_smart:
            user_text = user_text[1:].strip()
        # a YES only counts right after a full ORDER REVIEW
        last = next((m for m in reversed(self.history) if m["role"] == "assistant"), None)
        last_text = "".join(getattr(b, "text", "") for b in (last["content"] if last else []))
        self.approved = bool(YES.match(user_text)) and "ORDER REVIEW" in last_text
        model = MODEL_SMART if force_smart else self._pick_model(user_text)
        self.history.append({"role": "user", "content": user_text})
        # system prompt + tool list are identical on every call: cache them
        system = [{"type": "text", "text": build_system(), "cache_control": {"type": "ephemeral"}}]
        tools = [dict(t) for t in self.tools]
        tools[-1] = {**tools[-1], "cache_control": {"type": "ephemeral"}}
        errors = 0
        for step in range(25):  # max tool steps per message
            # auto mode: move up to the smart model if the fast one is struggling
            if self.mode == "auto" and model == MODEL_FAST and (errors >= 2 or step >= 10):
                model = MODEL_SMART
                self._strip_thinking()
                print("  -> switching to smart model")
            resp = await self.claude.messages.create(
                model=model, max_tokens=2000, system=system,
                tools=tools, messages=self._cached_messages(),
            )
            u = resp.usage
            print(f"  [{model}] in={u.input_tokens} cached={getattr(u, 'cache_read_input_tokens', 0) or 0} "
                  f"cache_write={getattr(u, 'cache_creation_input_tokens', 0) or 0} out={u.output_tokens}")
            self.history.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason != "tool_use":
                self._trim()
                reply = "".join(b.text for b in resp.content if b.type == "text").strip() or "(done)"
                if SHOW_MODEL:
                    reply += f"\n\n· {'sonnet' if model == MODEL_SMART else 'haiku'}"
                return reply
            results = []
            for b in resp.content:
                if b.type == "tool_use":
                    out, err = await self._run_tool(b.name, b.input)
                    errors += int(err and not out.startswith("APPROVAL_REQUIRED"))
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": out, "is_error": err})
            self.history.append({"role": "user", "content": results})
        return "I hit my step limit. Try a simpler request."


# ---------- Front ends ----------

async def run_cli(agent: Agent):
    print("\nGrocery agent ready. Type a request (Ctrl+C to quit).")
    while True:
        text = await asyncio.to_thread(input, "\nyou> ")
        if text.strip():
            print("\nagent> " + await agent.ask(text))


ACCESS_FILE = HERE / "allowed_chats.json"


def to_tg_html(text: str) -> str:
    """Telegram does not render markdown by default: convert **bold** / # headings to HTML."""
    t = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    t = re.sub(r"^#{1,6}\s*(.+)$", r"<b>\1</b>", t, flags=re.M)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    return t


def plain(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"\1", re.sub(r"^#{1,6}\s*", "", text, flags=re.M), flags=re.S)


def load_allowed() -> dict:
    """{chat_id: name}. Env IDs are always allowed; the first one is the owner."""
    saved = json.loads(ACCESS_FILE.read_text()) if ACCESS_FILE.exists() else {}
    for cid in TG_ALLOWED_IDS:
        saved.setdefault(cid, "owner" if cid == OWNER_ID else "from .env")
    return saved


def save_allowed(allowed: dict) -> None:
    ACCESS_FILE.write_text(json.dumps(allowed, indent=1))


async def run_telegram(agent: Agent):
    if not TG_TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN in .env (or run with --cli).")
    if not OWNER_ID:
        print("TELEGRAM_ALLOWED_CHAT_ID is empty: message your bot once and it will reply with your chat id.")
    api = f"https://api.telegram.org/bot{TG_TOKEN}"
    allowed = load_allowed()
    pending: dict[str, str] = {}  # chat_id -> display name
    offset = 0
    print(f"Telegram bot running. {len(allowed)} allowed chat(s). Message it from your phone.")
    async with httpx.AsyncClient(timeout=60) as http:

        async def send(chat_id, text):
            for i in range(0, len(text), 3500):
                chunk = text[i:i + 3500]
                r = await http.post(f"{api}/sendMessage",
                                    json={"chat_id": chat_id, "text": to_tg_html(chunk), "parse_mode": "HTML"})
                if not r.json().get("ok"):  # formatting rejected: send plain text instead
                    await http.post(f"{api}/sendMessage", json={"chat_id": chat_id, "text": plain(chunk)})

        async def handle_owner_command(text: str) -> bool:
            parts = text.split()
            cmd = parts[0].lower()
            if cmd == "/model":
                choice = parts[1].lower() if len(parts) > 1 else ""
                if choice in ("auto", "haiku", "sonnet"):
                    agent.mode = choice
                    await send(OWNER_ID, f"Model mode: {choice}")
                else:
                    await send(OWNER_ID, f"Model mode: {agent.mode}\n/model auto  (haiku, moves to sonnet when needed)"
                                         "\n/model haiku  (cheapest)\n/model sonnet  (smartest)"
                                         "\nTip: start any message with ! to use sonnet for that one request.")
                return True
            if cmd == "/prefs":
                sub = parts[1].lower() if len(parts) > 1 else "show"
                if sub == "add" and len(parts) > 2:
                    rule = text.split(None, 2)[2]
                    add_pref_line(rule); await send(OWNER_ID, f"Saved: {rule}")
                elif sub == "remove" and len(parts) > 2 and parts[2].isdigit():
                    gone = remove_pref_line(int(parts[2]))
                    await send(OWNER_ID, f"Removed: {gone}" if gone else "No such number. Send /prefs to see the list.")
                else:
                    lines = pref_lines()
                    body = "\n".join(f"{i}. {l.strip()[2:]}" for i, l in enumerate(lines, 1)) or "(empty)"
                    await send(OWNER_ID, "Preferences:\n" + body +
                               "\n\n/prefs add <rule>   e.g. /prefs add Coke: Diet Coke 1 can; else Coca-Cola 400ml PET"
                               "\n/prefs remove <number>")
                return True
            if cmd not in ("/allow", "/deny", "/users", "/remove"):
                return False
            if cmd == "/users":
                lines = [f"- {n} ({c})" for c, n in allowed.items()]
                lines += [f"- {n} ({c}) PENDING" for c, n in pending.items()]
                await send(OWNER_ID, "Users:\n" + "\n".join(lines))
                return True
            target = parts[1] if len(parts) > 1 else (list(pending)[-1] if pending and cmd != "/remove" else "")
            if not target:
                await send(OWNER_ID, f"Usage: {cmd} <chat id>")
                return True
            if cmd == "/allow" and (target in pending or target.lstrip("-").isdigit()):
                allowed[target] = pending.pop(target, f"user {target}"); save_allowed(allowed)
                await send(OWNER_ID, f"Added {allowed[target]}.")
                await send(target, "You're in. Tell me what to order, e.g. 'milk 500ml and 6 eggs'.")
            elif cmd == "/deny" and target in pending:
                name = pending.pop(target)
                await send(OWNER_ID, f"Denied {name}.")
                await send(target, "Sorry, access wasn't approved.")
            elif cmd == "/remove" and target in allowed and target != OWNER_ID:
                name = allowed.pop(target); save_allowed(allowed)
                await send(OWNER_ID, f"Removed {name}.")
            else:
                await send(OWNER_ID, f"No matching request for {target}. Send /users to see everyone.")
            return True

        while True:
            try:
                r = await http.get(f"{api}/getUpdates", params={"timeout": 50, "offset": offset})
                updates = r.json().get("result", [])
            except httpx.HTTPError:
                await asyncio.sleep(3); continue
            for u in updates:
                offset = u["update_id"] + 1
                msg = u.get("message") or {}
                chat = msg.get("chat", {})
                chat_id, text = str(chat.get("id", "")), (msg.get("text") or "").strip()
                if not text:
                    continue
                if not OWNER_ID:
                    await send(chat_id, f"Not set up yet. Your chat id is {chat_id}")
                    continue
                print(f"[{chat_id}] {text[:80]}")
                if chat_id == OWNER_ID and text.startswith("/") and await handle_owner_command(re.sub(r"^(/\w+)@\w+", r"\1", text)):
                    continue
                if chat_id not in allowed:
                    if chat_id not in pending:
                        name = " ".join(x for x in [chat.get("first_name"), chat.get("last_name")] if x) or "Someone"
                        if chat.get("username"):
                            name += f" (@{chat['username']})"
                        pending[chat_id] = name
                        await send(OWNER_ID, f"{name} wants to use the grocery bot.\nReply /allow {chat_id} or /deny {chat_id}")
                    await send(chat_id, "Access request sent to the owner. You'll get a message once approved.")
                    continue
                if text.lower() in ("/start",):
                    await send(chat_id, "Hi! Tell me what to order, e.g. 'milk 500ml and 6 eggs'.")
                    continue
                await http.post(f"{api}/sendChatAction", json={"chat_id": chat_id, "action": "typing"})
                agent.is_owner = chat_id == OWNER_ID
                try:
                    reply = await agent.ask(text)
                except Exception as e:  # noqa: BLE001
                    reply = f"Something broke: {e}"
                await send(chat_id, reply)


def clean_schema(schema: dict) -> tuple[dict, str]:
    """Claude's API rejects oneOf/anyOf/allOf at the top of a tool schema. Merge the
    variants' properties into one object and describe the rule in words instead."""
    combos = [k for k in ("oneOf", "anyOf", "allOf") if k in schema]
    if not combos:
        return schema, ""
    out = {k: v for k, v in schema.items() if k not in combos}
    out.setdefault("type", "object")
    props = dict(out.get("properties", {}))
    rules = []
    for k in combos:
        for variant in schema[k]:
            if not isinstance(variant, dict):
                continue
            for pk, pv in variant.get("properties", {}).items():
                props.setdefault(pk, pv)
            req = variant.get("required")
            if req:
                rules.append(" + ".join(req))
    out["properties"] = props
    note = ""
    if rules:
        joiner = "one of" if combos[0] in ("oneOf", "anyOf") else "all of"
        note = f" Input rule: provide {joiner}: " + "; ".join(sorted(set(rules))) + "."
    return out, note


async def hold_server(name: str, ready: asyncio.Future, stop: asyncio.Event) -> None:
    """Owns one Swiggy MCP connection for the life of the bot (each in its own task,
    so one server failing or dropping can't take the others down)."""
    url = f"{os.getenv('SWIGGY_BASE', 'https://mcp.swiggy.com')}/{name}"
    token_file = TOKEN_FILE if name == "im" else HERE / f".swiggy_tokens_{name}.json"
    try:
        hc = create_mcp_http_client(auth=swiggy_auth(url, token_file))
        async with streamable_http_client(url, http_client=hc) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                listed = (await session.list_tools()).tools
                ready.set_result((session, listed))
                await stop.wait()
    except BaseException as e:  # noqa: BLE001
        if not ready.done():
            ready.set_exception(RuntimeError(f"{type(e).__name__}: {e}"))
        elif not stop.is_set():
            print(f"Swiggy {name} connection dropped: {e!r}")


async def main():
    cli = "--cli" in sys.argv
    stop = asyncio.Event()
    holders = []
    route: dict = {}
    tools: list[dict] = []
    for name in SWIGGY_SERVERS:  # one at a time, so first-time logins don't overlap
        ready = asyncio.get_running_loop().create_future()
        holders.append(asyncio.create_task(hold_server(name, ready, stop)))
        try:
            session, listed = await ready
        except Exception as e:  # noqa: BLE001
            print(f"Could not connect to Swiggy {name} ({e}). Continuing without it.")
            continue
        added = []
        for t in listed:
            # same tool name on two servers (e.g. get_addresses): prefix the second one
            exposed = t.name if t.name not in route else f"{name}_{t.name}"[:64]
            route[exposed] = (session, t.name)
            schema, note = clean_schema(t.input_schema)
            desc = (t.description or "") + note
            if exposed != t.name:
                desc = f"[Swiggy {name}] " + desc
            tools.append({"name": exposed, "description": desc, "input_schema": schema})
            added.append(exposed)
        print(f"Connected to Swiggy {name}. {len(added)} tools: " + ", ".join(added))
    try:
        if not tools:
            sys.exit("No Swiggy server connected.")
        agent = Agent(route, tools)
        await (run_cli(agent) if cli else run_telegram(agent))
    finally:
        stop.set()
        await asyncio.gather(*holders, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBye.")
