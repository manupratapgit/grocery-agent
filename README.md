# Grocery & Food Agent

You chat on Telegram → Claude plans → Swiggy Instamart/Food tools search, build the cart, and order only after you say YES.

## What you need (have these before you start)
- MacBook with Python 3.11+ (`python3 --version`; if missing: `brew install python@3.12`)
- Anthropic API key with ~$5 credit: console.anthropic.com → API Keys
- Swiggy account (phone + OTP) with your Home address saved in the app
- Telegram on your phone

## Timeline

### Set up the project
```bash
cd ~/Downloads/grocery-agent        # wherever you unzipped it
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
open -e .env                         # paste your ANTHROPIC_API_KEY, save
open -e prefs.md                     # fill budget, diet, brands, usual list
```

### Connect Swiggy and test in the terminal
```bash
python agent.py --cli
```
- A browser opens the Swiggy login. Log in with phone + OTP. This happens once; tokens are saved in `.swiggy_tokens.json`.
- You should see `Connected to Swiggy. N tools: ...`. Note the tool names.
- Try: `what addresses do I have saved?` then `find amul butter 500g`.

### Test a real request (no order yet)
- `get ingredients for paneer butter masala for 2, I have onions and tomatoes, under ₹600`
- It should search, build a cart and send a summary ending in "Reply YES to place".
- Do NOT say yes yet. Check prices, quantities and address look right.

### Move it to your phone (Telegram)
1. In Telegram, open **@BotFather** → `/newbot` → pick a name → copy the token into `.env` as `TELEGRAM_BOT_TOKEN`.
2. Run `python agent.py` and send your bot any message. It replies with "Not allowed. Your chat id is 12345".
3. Put that number in `.env` as `TELEGRAM_ALLOWED_CHAT_ID`, stop (Ctrl+C) and run `python agent.py` again.
4. Message the bot from your phone. Only your chat can use it.

### First real order
- Small one: `order my usual list`. Read the summary, reply `YES`.
- Food works too: ask for a restaurant meal ("biryani under ₹400"). First start asks for a one-time Swiggy login for Food as well.

## Safety built in
- Any tool with place / checkout / confirm / book / pay / cancel in its name is blocked until you reply YES. One YES = one order.
- Only your Telegram chat id can talk to the bot.
- Budget and pantry rules come from `prefs.md`.

## If something breaks
- **Login page errors about scope**: set `SWIGGY_SCOPE=mcp:tools mcp:resources mcp:prompts` in `.env`, delete `.swiggy_tokens.json`, run again.
- **403 / "not approved" when placing an order**: Swiggy lets you build free on localhost, but production may need approval via the Swiggy Builders Club `/access` page. Search and carts still work; apply there for ordering.
- **Port 3030 busy**: change `OAUTH_CALLBACK_PORT` in `.env`.
- **Anything else**: open the folder in Claude Code, paste the error, and ask it to fix `agent.py`.
- **Re-login**: delete `.swiggy_tokens.json`.

## Preferences and buying history
- `prefs.md` is read fresh on every message, so edits apply without a restart.
- Edit it on the Mac, or from Telegram (owner only):
  - `/prefs` shows the numbered list
  - `/prefs add Coke: Diet Coke 1 can; else Coca-Cola 400ml PET`
  - `/prefs remove 3`
- The agent picks products in this order: rules in `prefs.md`, then your Swiggy go-to items and past orders, then it asks.
- When you pick between options or correct it, it saves a rule itself ("Saved to preferences"). Only the owner's choices are saved.
- `prefs.md` stays out of git (personal). `prefs.example.md` shows the format.

## Access (Telegram)
- First ID in `TELEGRAM_ALLOWED_CHAT_ID` is the owner.
- New people get "request sent"; the owner gets `/allow <id>` / `/deny <id>`. `/users` lists everyone, `/remove <id>` revokes.

## Ideas for v2
- Pantry memory: a tool that writes to `prefs.md` when you say "I have X now".
- Voice notes on Telegram → transcribe → same agent.
- Price check across Instamart and Food before ordering.

## Give it a try
Link to start the agent: https://t.me/GroceryManBot

## Models and cost
- Auto mode (default): Haiku for routine orders; moves to Sonnet for open-ended requests ("plan the week", recipes, party) or when Haiku hits errors.
- Telegram (owner): `/model` shows the mode, `/model auto | haiku | sonnet` switches live. Start any message with `!` to use Sonnet just for that request.
- Each reply ends with `· haiku` or `· sonnet`. Set `SHOW_MODEL=0` in `.env` to hide it.
- Prompt caching: instructions + Swiggy tool list (~14k tokens) are cached, so repeat calls read them at a fraction of the price. Terminal prints tokens per call (`in`, `cached`, `cache_write`, `out`).
- Optional `.env`: `MODEL_MODE`, `MODEL_FAST`, `MODEL_SMART`.
