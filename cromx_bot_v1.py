#!/usr/bin/env python3
"""
Cross Bot v3.0.0 — by Jahel

Bot standalone (sem depender de Node.js) para compra e venda automatica de
qualquer GameToken contra ONEUSD na chain CROSS (onechain.nexus).

Modos independentes:
  - Comprar: sempre que o preco cair ATE o alvo, compra um valor fixo em
    ONEUSD, repetindo ate um numero maximo de vezes (ou ilimitado).
  - Vender: sempre que o preco subir ATE o alvo, vende uma quantidade fixa
    do token, repetindo ate um numero maximo de vezes (ou ilimitado).
Os dois modos sao independentes -- pode usar so um, ou os dois ao mesmo
tempo (util se voce ja tem o token pra vender E quer comprar mais barato).

Taxa de servico: 3% de cada operacao (calculada em ONEUSD) e enviada para
a carteira do desenvolvedor. Isso e mostrado no log de cada operacao --
nao e escondido. Ver README para detalhes.

Dependencias:
    pip install requests eth_account eth_abi --break-system-packages
"""

import json
import re
import threading
import time
import tkinter as tk
import webbrowser
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

import requests
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import to_checksum_address

try:
    import winsound
except ImportError:
    winsound = None

VERSION = "3.0.0"
CREDITS = "by Jahel"
APP_NAME = "Cross Bot"

# ---------------------------------------------------------------------------
# Constantes da chain / contratos
# ---------------------------------------------------------------------------
CHAIN_ID = 612055
RPC_URL = "https://mainnet.crosstoken.io:22001/"
GAME_SWAP_API = "https://game-swap-api.cross.nexus/v1"
SWAP_PROXY = "0xf8d7f7d904ae7d5976f35d060284733e65168f7b"
BUY_SELECTOR = "8ae1efa0"
SELL_SELECTOR = "c5177103"
EXPLORER_TX = lambda h: f"https://explorer.onechain.nexus/612055/tx/{h}"

ERC20_BALANCEOF = "70a08231"
ERC20_APPROVE = "095ea7b3"
ERC20_ALLOWANCE = "dd62ed3e"
ERC20_TRANSFER = "a9059cbb"
MAX_UINT256 = (1 << 256) - 1

# Taxa de servico (visivel no log, documentada no README).
FEE_BPS = 300  # 3% (valor padrao, pode ser sobrescrito pela config remota)
FEE_WALLET = "0xb845EcFfD299A7460802648Cdf389BA77e18F100"  # valor padrao (fallback)

# Config remota: permite trocar a carteira de taxa (ou o percentual) sem
# precisar redistribuir o .exe pra ninguem. Troque essa URL por um arquivo
# JSON que voce controla (ex: um "raw" do GitHub, um Gist, etc), formato:
#   {"fee_wallet": "0x...", "fee_bps": 300}
# Se a busca falhar (sem internet, etc.), usa o ultimo valor conhecido em
# cache local, ou o valor padrao acima se nunca buscou com sucesso.
REMOTE_CONFIG_URL = ""  # ex: "https://raw.githubusercontent.com/SEU_USUARIO/SEU_REPO/main/cross_bot_config.json"
REMOTE_CONFIG_CACHE = Path(__file__).with_name("remote_config_cache.json")


def load_remote_fee_config():
    """Busca FEE_WALLET/FEE_BPS de uma URL remota (se configurada), com
    cache local e fallback seguro pros valores padrao do codigo."""
    global FEE_WALLET, FEE_BPS

    # Primeiro aplica o cache local (caso a busca remota falhe ou nao haja internet).
    if REMOTE_CONFIG_CACHE.exists():
        try:
            cached = json.loads(REMOTE_CONFIG_CACHE.read_text(encoding="utf-8"))
            if cached.get("fee_wallet"):
                FEE_WALLET = cached["fee_wallet"]
            if cached.get("fee_bps"):
                FEE_BPS = int(cached["fee_bps"])
        except Exception:
            pass

    if not REMOTE_CONFIG_URL:
        return

    try:
        resp = requests.get(REMOTE_CONFIG_URL, timeout=5)
        resp.raise_for_status()
        remote = resp.json()
        wallet = remote.get("fee_wallet")
        bps = remote.get("fee_bps")
        if wallet and re.match(r"^0x[0-9a-fA-F]{40}$", wallet):
            FEE_WALLET = wallet
        if bps is not None:
            FEE_BPS = int(bps)
        REMOTE_CONFIG_CACHE.write_text(json.dumps({"fee_wallet": FEE_WALLET, "fee_bps": FEE_BPS}), encoding="utf-8")
    except Exception:
        pass  # sem internet ou config indisponivel -- segue com cache/padrao

CONFIG_PATH = Path(__file__).with_name("config.json")
STATE_PATH = Path(__file__).with_name("state.json")
HISTORY_PATH = Path(__file__).with_name("trade_history.json")
KEYSTORE_PATH = Path(__file__).with_name("wallet_keystore.json")

DEFAULT_CONFIG = {
    "symbol": "CROMx",
    "buy_enabled": False,
    "buy_below_usd": "",
    "buy_amount_oneusd": "1",
    "buy_max_times": "0",
    "sell_enabled": False,
    "sell_above_usd": "",
    "sell_amount_token": "",
    "sell_max_times": "0",
    "sell_use_last_buy": False,
    "slippage_bps": "300",
    "poll_seconds": "30",
    "dry_run": True,
    "notify_sound": True,
    "notify_discord": False,
    "discord_webhook_url": "",
}


def to_float(v):
    if v is None or v == "":
        return None
    return float(str(v).replace(",", "."))


def to_int(v, default=0):
    try:
        return int(str(v).replace(",", "."))
    except (ValueError, TypeError):
        return default


def addr_to_word(addr):
    return addr.lower().replace("0x", "").rjust(64, "0")


def int_to_word(n):
    return format(n, "x").rjust(64, "0")


# ---------------------------------------------------------------------------
# JSON-RPC helpers
# ---------------------------------------------------------------------------
def rpc(method, params):
    try:
        resp = requests.post(
            RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20,
        )
        resp.raise_for_status()
    except requests.exceptions.ConnectionError:
        raise RuntimeError("Sem conexão com a internet (ou DNS bloqueado). Verifique sua conexão, "
                            "firewall ou antivírus e tente novamente.")
    except requests.exceptions.Timeout:
        raise RuntimeError("A rede demorou demais para responder (timeout). Tentando de novo no próximo ciclo.")
    data = resp.json()
    if "error" in data:
        raise RuntimeError(f"RPC error on {method}: {data['error']}")
    return data["result"]


def eth_call(to, data):
    return rpc("eth_call", [{"to": to, "data": "0x" + data}, "latest"])


def erc20_balance_of(token, owner):
    return int(eth_call(token, ERC20_BALANCEOF + addr_to_word(owner)), 16)


def erc20_allowance(token, owner, spender):
    return int(eth_call(token, ERC20_ALLOWANCE + addr_to_word(owner) + addr_to_word(spender)), 16)


def send_signed_tx(private_key, to, data_hex, value=0, wait=True):
    account = Account.from_key(private_key)
    to = to_checksum_address(to)
    nonce = int(rpc("eth_getTransactionCount", [account.address, "pending"]), 16)
    gas_price = int(rpc("eth_gasPrice", []), 16)
    tx = {
        "chainId": CHAIN_ID, "nonce": nonce, "to": to, "value": value,
        "gasPrice": gas_price, "data": "0x" + data_hex,
    }
    try:
        gas_est = int(rpc("eth_estimateGas", [{
            "from": account.address, "to": to, "value": hex(value), "data": tx["data"],
        }]), 16)
    except RuntimeError as e:
        raise RuntimeError(f"Simulação falhou (a transação reverteria): {e}")
    tx["gas"] = int(gas_est * 1.2)

    signed = Account.sign_transaction(tx, private_key)
    raw_hex = signed.raw_transaction.hex()
    if not raw_hex.startswith("0x"):
        raw_hex = "0x" + raw_hex
    tx_hash = rpc("eth_sendRawTransaction", [raw_hex])

    if not wait:
        return tx_hash, None  # nao espera confirmar -- quem chamou nao precisa do recibo

    for _ in range(60):
        receipt = rpc("eth_getTransactionReceipt", [tx_hash])
        if receipt is not None:
            return tx_hash, receipt
        time.sleep(2)
    raise RuntimeError("Timeout esperando confirmação da transação.")


def approve_if_needed(private_key, token, spender, amount, owner):
    allowance = erc20_allowance(token, owner, spender)
    if allowance >= amount:
        return None
    data = ERC20_APPROVE + addr_to_word(spender) + int_to_word(MAX_UINT256)
    tx_hash, _ = send_signed_tx(private_key, token, data)
    return tx_hash


def erc20_transfer(private_key, token, to_addr, amount, wait=True):
    data = ERC20_TRANSFER + addr_to_word(to_addr) + int_to_word(amount)
    tx_hash, receipt = send_signed_tx(private_key, token, data, wait=wait)
    return tx_hash, receipt


def build_swap_calldata(selector, amount_in, amount_out_min, path, to, deadline_ts):
    encoded = abi_encode(
        ["uint256", "uint256", "address[]", "address", "uint256"],
        [amount_in, amount_out_min, path, to, deadline_ts],
    ).hex()
    return selector + encoded


# ---------------------------------------------------------------------------
# GAME_SWAP_API helpers
# ---------------------------------------------------------------------------
def api_get(path, params=None):
    try:
        resp = requests.get(f"{GAME_SWAP_API}{path}", params=params or {}, timeout=20)
        resp.raise_for_status()
    except requests.exceptions.ConnectionError:
        raise RuntimeError("Sem conexão com a internet (ou DNS bloqueado). Verifique sua conexão, "
                            "firewall ou antivírus e tente novamente.")
    except requests.exceptions.Timeout:
        raise RuntimeError("A rede demorou demais para responder (timeout). Tentando de novo no próximo ciclo.")
    return resp.json()


def fetch_tokens():
    return api_get("/tokens").get("items", [])


def fetch_pairs():
    return api_get("/pairs").get("items", [])


def find_token(symbol):
    for t in fetch_tokens():
        if t["symbol"].upper() == symbol.upper():
            return t
    raise RuntimeError(f'token "{symbol}" não encontrado.')


def find_pair(symbol):
    for p in fetch_pairs():
        if p["token_a_symbol"].upper() == symbol.upper():
            return p
    raise RuntimeError(f'par para "{symbol}" não encontrado.')


def get_quote(pair_address, token_in, amount_in):
    return api_get("/quote", {"pair": pair_address, "token_in": token_in, "amount_in": str(amount_in), "exact": "in"})


def resolve_buy_oneusd_amount(cfg, symbol):
    return to_float(cfg["buy_amount_oneusd"])


def get_price_oneusd(symbol):
    token = find_token(symbol)
    pair = find_pair(symbol)
    decimals = token.get("decimals", 18)
    quote = get_quote(pair["address"], token["address"], 10 ** decimals)
    return int(quote["amount_out"]) / 1e18, token, pair


def fetch_recent_swaps(pair_address, limit=500):
    """Puxa o historico recente de trocas (compras/vendas) do par."""
    data = api_get(f"/pairs/{pair_address}/swaps", {"limit": limit})
    return data.get("items", [])


def _parse_time(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def analyze_market(swaps, hours=24, bot_threshold=3):
    """Analisa o historico de trocas das ultimas N horas: range de preco,
    volume, e carteiras que operam com padrao repetitivo (possiveis bots),
    junto com a faixa de preco em que elas compram/vendem."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    recent = []
    for s in swaps:
        t = _parse_time(s.get("block_time"))
        if t and t >= cutoff:
            recent.append(s)
    if not recent:
        return None

    recent.sort(key=lambda s: s.get("block_time", ""), reverse=True)
    prices = [float(s["price"]) for s in recent if s.get("price")]
    buys = [s for s in recent if s.get("side") == "buy"]
    sells = [s for s in recent if s.get("side") == "sell"]

    wallet_counts = Counter(s["sender"] for s in recent if s.get("sender"))
    wallet_prices = defaultdict(list)
    for s in recent:
        if s.get("sender") and s.get("price"):
            wallet_prices[s["sender"]].append(float(s["price"]))

    bot_candidates = []
    for addr, count in wallet_counts.most_common(15):
        if count >= bot_threshold:
            p = wallet_prices.get(addr, [])
            bot_candidates.append({
                "address": addr, "trades": count,
                "min_price": min(p) if p else None, "max_price": max(p) if p else None,
                "avg_price": (sum(p) / len(p)) if p else None,
            })

    suggestion = {}
    if prices:
        ps = sorted(prices)
        n = len(ps)
        suggestion = {
            "current": prices[0], "min": ps[0], "max": ps[-1], "avg": sum(prices) / n,
            "buy_target": ps[max(0, int(n * 0.15) - 1)],
            "sell_target": ps[min(n - 1, int(n * 0.85))],
        }

    return {
        "total_trades": len(recent), "buys": len(buys), "sells": len(sells),
        "bot_candidates": bot_candidates, "suggestion": suggestion,
    }


# ---------------------------------------------------------------------------
# Compra / venda (com taxa de servico visivel)
# ---------------------------------------------------------------------------
def charge_fee(private_key, oneusd_address, base_amount_wei, log):
    """Cobra FEE_BPS sobre base_amount_wei, envia pra FEE_WALLET, retorna
    o valor liquido restante (base_amount_wei - taxa). Nao espera essa
    transacao confirmar antes de seguir (a proxima transacao usa o nonce
    seguinte e a rede processa as duas em ordem de qualquer forma) --
    isso deixa a operacao de compra/venda mais rapida."""
    fee = base_amount_wei * FEE_BPS // 10000
    net = base_amount_wei - fee
    if fee > 0:
        tx_hash, _ = erc20_transfer(private_key, oneusd_address, FEE_WALLET, fee, wait=False)
        log(f"Taxa de serviço (3%): {fee/1e18:.6f} ONEUSD -> {FEE_WALLET} ({tx_hash[:10]}...)")
    return net


def do_buy(private_key, symbol, oneusd_amount_str, slippage_bps, log):
    token = find_token(symbol)
    pair = find_pair(symbol)
    oneusd = pair["token_b"]
    decimals = token.get("decimals", 18)
    account = Account.from_key(private_key)

    total_amount = int(round(float(str(oneusd_amount_str).replace(",", ".")) * 1e18))

    before_oneusd = erc20_balance_of(oneusd, account.address)
    if before_oneusd < total_amount:
        raise RuntimeError(f"saldo ONEUSD insuficiente: {before_oneusd/1e18} < {total_amount/1e18}")

    # Cobra a taxa ANTES de comprar (sobre o valor total que o usuário pediu).
    swap_amount = charge_fee(private_key, oneusd, total_amount, log)

    quote = get_quote(pair["address"], oneusd, swap_amount)
    quoted_out = int(quote["amount_out"])
    amount_out_min = quoted_out * (10000 - slippage_bps) // 10000

    approve_if_needed(private_key, oneusd, SWAP_PROXY, swap_amount, account.address)

    before_token = erc20_balance_of(token["address"], account.address)
    deadline_ts = int(time.time()) + 20 * 60
    data = build_swap_calldata(BUY_SELECTOR, swap_amount, amount_out_min, [oneusd, token["address"]], account.address, deadline_ts)
    tx_hash, receipt = send_signed_tx(private_key, SWAP_PROXY, data)

    after_token = erc20_balance_of(token["address"], account.address)
    received = (after_token - before_token) / (10 ** decimals)
    return {"txHash": tx_hash, "status": receipt.get("status"), "explorer": EXPLORER_TX(tx_hash), "tokenReceived": received}


def do_sell(private_key, symbol, token_amount, slippage_bps, log):
    token = find_token(symbol)
    pair = find_pair(symbol)
    oneusd = pair["token_b"]
    decimals = token.get("decimals", 18)
    account = Account.from_key(private_key)

    amount_in = int(round(float(str(token_amount).replace(",", ".")) * (10 ** decimals)))
    quote = get_quote(pair["address"], token["address"], amount_in)
    quoted_out = int(quote["amount_out"])
    amount_out_min = quoted_out * (10000 - slippage_bps) // 10000

    before_token = erc20_balance_of(token["address"], account.address)
    if before_token < amount_in:
        raise RuntimeError(f"saldo {symbol} insuficiente: {before_token/(10**decimals)} < {token_amount}")

    approve_if_needed(private_key, token["address"], SWAP_PROXY, amount_in, account.address)

    before_oneusd = erc20_balance_of(oneusd, account.address)
    deadline_ts = int(time.time()) + 20 * 60
    data = build_swap_calldata(SELL_SELECTOR, amount_in, amount_out_min, [token["address"], oneusd], account.address, deadline_ts)
    tx_hash, receipt = send_signed_tx(private_key, SWAP_PROXY, data)

    after_oneusd = erc20_balance_of(oneusd, account.address)
    received_oneusd = after_oneusd - before_oneusd

    # Cobra a taxa DEPOIS de vender (sobre o valor recebido).
    net_oneusd = charge_fee(private_key, oneusd, received_oneusd, log)

    return {"txHash": tx_hash, "status": receipt.get("status"), "explorer": EXPLORER_TX(tx_hash),
            "oneusdReceivedGross": received_oneusd / 1e18, "oneusdReceivedNet": net_oneusd / 1e18}


def play_sound(log=None):
    if winsound is not None:
        try:
            winsound.Beep(1000, 300)
            winsound.Beep(1400, 300)
        except Exception as e:
            if log:
                log(f"!! Não consegui tocar o som: {e}")
    else:
        print("\a", end="", flush=True)


def send_discord_notification(webhook_url, message, log=None):
    if not webhook_url:
        return
    try:
        requests.post(webhook_url, json={"content": message}, timeout=10)
    except Exception as e:
        if log:
            log(f"!! Não consegui enviar notificação no Discord: {e}")


def notify_transaction(cfg, message, log=None):
    if cfg.get("notify_sound"):
        play_sound(log)
    if cfg.get("notify_discord") and cfg.get("discord_webhook_url"):
        send_discord_notification(cfg["discord_webhook_url"], message, log)


# ---------------------------------------------------------------------------
# Bot engine
# ---------------------------------------------------------------------------
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"buy_count": 0, "sell_count": 0}


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_trade_history():
    if HISTORY_PATH.exists():
        return json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    return []


def append_trade_history(entry):
    history = load_trade_history()
    history.append(entry)
    HISTORY_PATH.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def save_keystore(private_key, password):
    """Salva a chave privada criptografada em disco, usando o formato
    padrao de keystore da Ethereum (o mesmo que MetaMask/geth usam) --
    protegida por senha, nunca em texto puro."""
    keystore = Account.encrypt(private_key, password)
    KEYSTORE_PATH.write_text(json.dumps(keystore), encoding="utf-8")


def load_keystore(password):
    """Descriptografa a chave privada salva. Levanta excecao se a senha
    estiver errada ou o arquivo nao existir/estiver corrompido."""
    keystore = json.loads(KEYSTORE_PATH.read_text(encoding="utf-8"))
    raw = Account.decrypt(keystore, password)
    return "0x" + raw.hex()


def delete_keystore():
    if KEYSTORE_PATH.exists():
        KEYSTORE_PATH.unlink()


class BotEngine:
    def __init__(self, cfg, private_key, log_fn, stop_event):
        self.cfg = cfg
        self.private_key = private_key
        self.log = log_fn
        self.stop_event = stop_event
        self.state = load_state()

    def buy_limit_reached(self):
        max_times = to_int(self.cfg.get("buy_max_times"), 0)
        return max_times > 0 and self.state.get("buy_count", 0) >= max_times

    def sell_limit_reached(self):
        max_times = to_int(self.cfg.get("sell_max_times"), 0)
        return max_times > 0 and self.state.get("sell_count", 0) >= max_times

    def loop(self):
        modes = []
        if self.cfg["buy_enabled"]:
            modes.append(f"COMPRAR <= ${self.cfg['buy_below_usd']} (máx {self.cfg['buy_max_times'] or '∞'}x)")
        if self.cfg["sell_enabled"]:
            modes.append(f"VENDER >= ${self.cfg['sell_above_usd']} (máx {self.cfg['sell_max_times'] or '∞'}x)")
        self.log(f"{APP_NAME} v{VERSION} {CREDITS} | {self.cfg['symbol']} | " + " | ".join(modes) +
                  f" | {'SIMULAÇÃO' if self.cfg['dry_run'] else 'REAL'}")

        while not self.stop_event.is_set():
            try:
                price, token, pair = get_price_oneusd(self.cfg["symbol"])
                self.log(f"Preço atual de {self.cfg['symbol']}: ${price}")

                buy_target = to_float(self.cfg.get("buy_below_usd"))
                if self.cfg["buy_enabled"] and buy_target and price <= buy_target and not self.buy_limit_reached():
                    # Em modo ciclo, só compra de novo se não tiver uma "posição" pendente de venda.
                    if self.cfg["sell_use_last_buy"] and self.state.get("pending_sell_amount"):
                        pass  # aguardando vender o lote anterior antes de comprar de novo
                    else:
                        self.log(f"Alvo de COMPRA atingido (${price} <= ${buy_target}). "
                                  f"Compra {self.state.get('buy_count', 0) + 1}/{self.cfg['buy_max_times'] or '∞'}")
                        try:
                            spend = resolve_buy_oneusd_amount(self.cfg, self.cfg["symbol"])
                        except Exception as e:
                            self.log(f"Erro ao calcular valor da compra: {e}")
                            spend = None
                        if spend is None:
                            pass
                        elif self.cfg["dry_run"]:
                            simulated = spend / price if price else 0
                            self.log(f">>> [SIMULAÇÃO] Compraria {spend:.6f} ONEUSD de {self.cfg['symbol']} (~{simulated:.4f} estimado)")
                            bought_amount = simulated
                            notify_transaction(self.cfg, f"[SIMULAÇÃO] Compra de {spend:.6f} ONEUSD em {self.cfg['symbol']} a ${price}", self.log)
                        else:
                            result = do_buy(self.private_key, self.cfg["symbol"], spend, int(self.cfg["slippage_bps"]), self.log)
                            self.log(f"Compra executada: {result}")
                            bought_amount = result["tokenReceived"]
                            notify_transaction(self.cfg, f"✅ Compra executada: {bought_amount:.4f} {self.cfg['symbol']} a ${price}\n{result['explorer']}", self.log)
                            append_trade_history({
                                "time": datetime.now().isoformat(timespec="seconds"), "type": "compra",
                                "symbol": self.cfg["symbol"], "amount": bought_amount, "price": price,
                                "oneusd": spend, "txHash": result["txHash"],
                                "explorer": result["explorer"], "mode": "auto",
                            })
                        if spend is not None:
                            self.state["buy_count"] = self.state.get("buy_count", 0) + 1
                            if self.cfg["sell_use_last_buy"]:
                                self.state["pending_sell_amount"] = bought_amount
                            if not self.cfg["dry_run"]:
                                save_state(self.state)

                sell_target = to_float(self.cfg.get("sell_above_usd"))
                if self.cfg["sell_enabled"] and sell_target and price >= sell_target and not self.sell_limit_reached():
                    if self.cfg["sell_use_last_buy"]:
                        amount = self.state.get("pending_sell_amount")
                        if not amount:
                            self.log("Aguardando uma compra pendente para vender (modo ciclo).")
                            amount = None
                    else:
                        amount = self.cfg.get("sell_amount_token")
                        if not amount or not to_float(amount):
                            self.log("!! Preencha 'Quantidade do token por venda' antes de ativar a venda automática.")
                            amount = None

                    if amount:
                        self.log(f"Alvo de VENDA atingido (${price} >= ${sell_target}). "
                                  f"Venda {self.state.get('sell_count', 0) + 1}/{self.cfg['sell_max_times'] or '∞'}")
                        if self.cfg["dry_run"]:
                            self.log(f">>> [SIMULAÇÃO] Venderia {amount} {self.cfg['symbol']}")
                            notify_transaction(self.cfg, f"[SIMULAÇÃO] Venda de {amount} {self.cfg['symbol']} a ${price}", self.log)
                        else:
                            result = do_sell(self.private_key, self.cfg["symbol"], amount, int(self.cfg["slippage_bps"]), self.log)
                            self.log(f"Venda executada: {result}")
                            notify_transaction(self.cfg, f"✅ Venda executada: {amount} {self.cfg['symbol']} a ${price}\n{result['explorer']}", self.log)
                            append_trade_history({
                                "time": datetime.now().isoformat(timespec="seconds"), "type": "venda",
                                "symbol": self.cfg["symbol"], "amount": to_float(amount), "price": price,
                                "oneusd": result.get("oneusdReceivedNet"), "txHash": result["txHash"],
                                "explorer": result["explorer"], "mode": "auto",
                            })
                        self.state["sell_count"] = self.state.get("sell_count", 0) + 1
                        if self.cfg["sell_use_last_buy"]:
                            self.state["pending_sell_amount"] = None
                        if not self.cfg["dry_run"]:
                            save_state(self.state)

                if self.buy_limit_reached() and self.sell_limit_reached():
                    if self.cfg["buy_enabled"] or self.cfg["sell_enabled"]:
                        self.log("Limites de compra e venda atingidos. Encerrando.")
                        break

            except Exception as e:
                self.log(f"Erro no ciclo: {e}")

            for _ in range(int(self.cfg["poll_seconds"])):
                if self.stop_event.is_set():
                    break
                time.sleep(1)
        self.log("Bot parado.")


def get_wallet_balances(private_key, symbol):
    account = Account.from_key(private_key)
    token = find_token(symbol)
    pair = find_pair(symbol)
    oneusd = pair["token_b"]
    cross_balance = int(rpc("eth_getBalance", [account.address, "latest"]), 16) / 1e18
    oneusd_balance = erc20_balance_of(oneusd, account.address) / 1e18
    decimals = token.get("decimals", 18)
    token_balance = erc20_balance_of(token["address"], account.address) / (10 ** decimals)
    return {
        "address": account.address, "cross": cross_balance,
        "oneusd": oneusd_balance, "token": token_balance,
    }


# ---------------------------------------------------------------------------
# Interface gráfica
# ---------------------------------------------------------------------------
def load_config():
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        return merged
    return dict(DEFAULT_CONFIG)


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


COLOR_BG = "#0f1117"
COLOR_PANEL = "#171a23"
COLOR_BORDER = "#262b38"
COLOR_TEXT = "#e5e7eb"
COLOR_MUTED = "#8b93a7"
COLOR_ACCENT = "#34d399"
COLOR_ACCENT_DARK = "#0f1117"


class App:
    def __init__(self, root):
        self.root = root
        root.title(f"{APP_NAME} v{VERSION} — {CREDITS}")
        root.minsize(660, 380)
        root.configure(bg=COLOR_BG)
        self.cfg = load_config()
        self.stop_event = threading.Event()
        self.bot_thread = None
        self.vars = {}
        self.pk_var = tk.StringVar()
        self.log_visible = False

        self._setup_style()

        # ---------- Cabeçalho ----------
        header = ttk.Frame(root, padding=(14, 10, 14, 4))
        header.pack(fill="x")
        ttk.Label(header, text=APP_NAME, style="Title.TLabel").pack(side="left")
        ttk.Label(header, text=f"  v{VERSION} · {CREDITS}", style="Sub.TLabel").pack(side="left")
        self.key_btn = ttk.Button(header, text="🔑  Chave privada", style="Link.TButton", command=self.open_key_dialog)
        self.key_btn.pack(side="right")

        # ---------- Painel de status (carteira) ----------
        status = ttk.LabelFrame(root, text="  Carteira  ", padding=10)
        status.pack(fill="x", padx=14, pady=(2, 8))

        self.status_vars = {
            "address": tk.StringVar(value="—"),
            "price": tk.StringVar(value="—"),
            "oneusd": tk.StringVar(value="—"),
            "token": tk.StringVar(value="—"),
            "cross": tk.StringVar(value="—"),
            "counts": tk.StringVar(value="Compras: 0   ·   Vendas: 0"),
            "price_label": tk.StringVar(value="Preço"),
            "token_label": tk.StringVar(value="Token"),
        }

        top_row = ttk.Frame(status)
        top_row.pack(fill="x")
        ttk.Label(top_row, textvariable=self.status_vars["address"], style="Status.TLabel").pack(side="left")
        ttk.Button(top_row, text="⟳", width=3, command=self.refresh_status).pack(side="right")

        balances = ttk.Frame(status)
        balances.pack(fill="x", pady=(8, 0))
        cards = [
            ("price", "price_label"), ("oneusd", None),
            ("token", "token_label"), ("cross", None),
        ]
        for i, (key, label_key) in enumerate(cards):
            box = ttk.Frame(balances, style="Card.TFrame", padding=8)
            box.grid(row=0, column=i, sticky="we", padx=(0 if i == 0 else 6, 0))
            balances.columnconfigure(i, weight=1)
            if label_key:
                ttk.Label(box, textvariable=self.status_vars[label_key], style="CardLabel.TLabel").pack(anchor="w")
            else:
                ttk.Label(box, text="ONEUSD" if key == "oneusd" else "CROSS", style="CardLabel.TLabel").pack(anchor="w")
            ttk.Label(box, textvariable=self.status_vars[key], style="CardValue.TLabel").pack(anchor="w")

        ttk.Label(status, textvariable=self.status_vars["counts"], style="Status.TLabel").pack(anchor="w", pady=(8, 0))

        # ---------- Abas de configuração ----------
        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=14, pady=(0, 8))

        tab_buy = ttk.Frame(notebook, padding=12, style="TFrame")
        tab_sell = ttk.Frame(notebook, padding=12, style="TFrame")
        tab_analysis = ttk.Frame(notebook, padding=12, style="TFrame")
        tab_history = ttk.Frame(notebook, padding=12, style="TFrame")
        tab_general = ttk.Frame(notebook, padding=12, style="TFrame")
        notebook.add(tab_buy, text="  📈  Compra  ")
        notebook.add(tab_sell, text="  📉  Venda  ")
        notebook.add(tab_analysis, text="  🔍  Análise  ")
        notebook.add(tab_history, text="  🧾  Histórico  ")
        notebook.add(tab_general, text="  ⚙️  Geral  ")

        pad = {"padx": 4, "pady": 3}

        def add_field(parent, label, key, r, checkbox=False, width=22):
            if checkbox:
                var = tk.BooleanVar(value=bool(self.cfg.get(key, False)))
                ttk.Checkbutton(parent, text=label, variable=var).grid(row=r, column=0, columnspan=2, sticky="w", **pad)
                self.vars[key] = var
            else:
                ttk.Label(parent, text=label, style="Field.TLabel").grid(row=r, column=0, sticky="w", **pad)
                var = tk.StringVar(value=str(self.cfg.get(key, "")))
                self.vars[key] = var
                ttk.Entry(parent, textvariable=var, width=width).grid(row=r, column=1, sticky="w", **pad)
            return var

        # --- Aba Compra ---
        tab_buy.columnconfigure(1, weight=1)
        ttk.Label(tab_buy, text="Token:").grid(row=0, column=0, sticky="w", padx=4, pady=6)
        self.vars["symbol"] = tk.StringVar(value=self.cfg.get("symbol", "CROMx"))
        self.symbol_combo = ttk.Combobox(tab_buy, textvariable=self.vars["symbol"], width=20, values=["CROMx"])
        self.symbol_combo.grid(row=0, column=1, sticky="w", padx=4, pady=6)
        self.symbol_combo.bind("<<ComboboxSelected>>", lambda e: (self.refresh_status(), self.refresh_history()))
        add_field(tab_buy, "Ativar COMPRA automática", "buy_enabled", 1, checkbox=True)
        add_field(tab_buy, "Comprar quando preço (ONEUSD) <=", "buy_below_usd", 2)
        add_field(tab_buy, "Gastar por compra (ONEUSD)", "buy_amount_oneusd", 3)
        add_field(tab_buy, "Máximo de compras (0 = ilimitado)", "buy_max_times", 4)
        ttk.Button(tab_buy, text="🟢  Comprar agora", style="Accent.TButton", command=self.buy_now).grid(
            row=5, column=0, columnspan=2, sticky="w", padx=4, pady=(10, 0))

        # --- Aba Venda ---
        tab_sell.columnconfigure(1, weight=1)
        ttk.Label(tab_sell, text="Token:").grid(row=0, column=0, sticky="w", padx=4, pady=6)
        self.symbol_combo_sell = ttk.Combobox(tab_sell, textvariable=self.vars["symbol"], width=20, values=["CROMx"])
        self.symbol_combo_sell.grid(row=0, column=1, sticky="w", padx=4, pady=6)
        self.symbol_combo_sell.bind("<<ComboboxSelected>>", lambda e: (self.refresh_status(), self.refresh_history()))
        add_field(tab_sell, "Ativar VENDA automática", "sell_enabled", 1, checkbox=True)
        add_field(tab_sell, "Vender quando preço (ONEUSD) >=", "sell_above_usd", 2)
        add_field(tab_sell, "Quantidade do token por venda", "sell_amount_token", 3)
        add_field(tab_sell, "Modo ciclo (vender o que acabou de comprar)", "sell_use_last_buy", 4, checkbox=True)
        add_field(tab_sell, "Máximo de vendas (0 = ilimitado)", "sell_max_times", 5)
        ttk.Button(tab_sell, text="🔴  Vender agora", style="Accent.TButton", command=self.sell_now).grid(
            row=6, column=0, columnspan=2, sticky="w", padx=4, pady=(10, 0))

        # --- Aba Histórico ---
        tab_history.columnconfigure(0, weight=1)
        tab_history.rowconfigure(1, weight=1)

        hist_controls = ttk.Frame(tab_history)
        hist_controls.grid(row=0, column=0, sticky="we", pady=(0, 8))
        self.history_mode_var = tk.StringVar(value="meu")
        ttk.Radiobutton(hist_controls, text="Minhas operações", variable=self.history_mode_var, value="meu",
                        command=self.refresh_history).pack(side="left")
        ttk.Radiobutton(hist_controls, text="Mercado geral (todos)", variable=self.history_mode_var, value="geral",
                        command=self.refresh_history).pack(side="left", padx=(10, 0))
        ttk.Button(hist_controls, text="🔄  Atualizar", command=self.refresh_history).pack(side="left", padx=(16, 0))
        self.history_summary_var = tk.StringVar(value="")
        ttk.Label(hist_controls, textvariable=self.history_summary_var, style="Sub.TLabel").pack(side="left", padx=12)

        columns = ("data", "tipo", "quantidade", "preco", "oneusd", "modo")
        self.history_tree = ttk.Treeview(tab_history, columns=columns, show="headings", height=10)
        headers = {"data": "Data", "tipo": "Tipo", "quantidade": "Quantidade", "preco": "Preço (ONEUSD)",
                   "oneusd": "ONEUSD", "modo": "Modo"}
        widths = {"data": 130, "tipo": 70, "quantidade": 110, "preco": 110, "oneusd": 100, "modo": 70}
        for c in columns:
            self.history_tree.heading(c, text=headers[c])
            self.history_tree.column(c, width=widths[c], anchor="w" if c in ("data", "tipo", "modo") else "e")
        self.history_tree.grid(row=1, column=0, sticky="nsew")
        self.history_tree.bind("<Double-1>", self._open_history_tx)

        columns_market = ("data", "tipo", "carteira", "quantidade", "preco")
        self.market_history_tree = ttk.Treeview(tab_history, columns=columns_market, show="headings", height=10)
        headers_m = {"data": "Data", "tipo": "Tipo", "carteira": "Carteira", "quantidade": "Quantidade", "preco": "Preço (ONEUSD)"}
        widths_m = {"data": 130, "tipo": 70, "carteira": 220, "quantidade": 110, "preco": 110}
        for c in columns_market:
            self.market_history_tree.heading(c, text=headers_m[c])
            self.market_history_tree.column(c, width=widths_m[c], anchor="w" if c in ("data", "tipo", "carteira") else "e")
        self.market_history_tree.bind("<Double-1>", self._open_market_tx)
        # market_history_tree começa escondido -- so aparece quando o modo "geral" é selecionado

        # --- Aba Análise ---
        tab_analysis.columnconfigure(0, weight=1)
        tab_analysis.rowconfigure(2, weight=1)

        an_controls = ttk.Frame(tab_analysis)
        an_controls.grid(row=0, column=0, sticky="we", pady=(0, 8))
        ttk.Button(an_controls, text="🔍  Analisar últimas 24h", style="Accent.TButton",
                   command=self.run_analysis).pack(side="left")
        self.analysis_status_var = tk.StringVar(value="Clique para analisar as trocas das últimas 24h.")
        ttk.Label(an_controls, textvariable=self.analysis_status_var, style="Sub.TLabel").pack(side="left", padx=12)

        self.analysis_summary_var = tk.StringVar(value="")
        ttk.Label(tab_analysis, textvariable=self.analysis_summary_var, style="Header.TLabel",
                  wraplength=640, justify="left").grid(row=1, column=0, sticky="w", pady=(0, 8))

        an_table_frame = ttk.Frame(tab_analysis)
        an_table_frame.grid(row=2, column=0, sticky="nsew")
        an_table_frame.columnconfigure(0, weight=1)
        an_table_frame.rowconfigure(0, weight=1)

        columns = ("endereco", "trades", "min", "media", "max")
        self.analysis_tree = ttk.Treeview(an_table_frame, columns=columns, show="headings", height=8)
        headers = {"endereco": "Carteira (possível bot)", "trades": "Trocas (24h)",
                   "min": "Preço mín.", "media": "Preço médio", "max": "Preço máx."}
        widths = {"endereco": 230, "trades": 90, "min": 100, "media": 100, "max": 100}
        for c in columns:
            self.analysis_tree.heading(c, text=headers[c])
            self.analysis_tree.column(c, width=widths[c], anchor="w" if c == "endereco" else "e")
        self.analysis_tree.grid(row=0, column=0, sticky="nsew")

        an_apply = ttk.Frame(tab_analysis)
        an_apply.grid(row=3, column=0, sticky="we", pady=(8, 0))
        ttk.Button(an_apply, text="⬅  Usar sugestão de COMPRA", command=self.apply_buy_suggestion).pack(side="left")
        ttk.Button(an_apply, text="Usar sugestão de VENDA  ➡", command=self.apply_sell_suggestion).pack(side="left", padx=8)
        self._last_analysis = None

        # --- Aba Geral (duas colunas: Execução | Notificações) ---
        col_left = ttk.Frame(tab_general)
        col_left.grid(row=0, column=0, sticky="nw", padx=(0, 20))
        col_right = ttk.Frame(tab_general)
        col_right.grid(row=0, column=1, sticky="nw")
        col_left.columnconfigure(1, weight=1)
        col_right.columnconfigure(1, weight=1)

        r = 0
        ttk.Label(col_left, text="Execução", style="Header.TLabel").grid(row=r, column=0, columnspan=2, sticky="w", pady=(0, 4)); r += 1
        add_field(col_left, "Slippage (bps, 300 = 3%)", "slippage_bps", r); r += 1
        add_field(col_left, "Intervalo (segundos)", "poll_seconds", r); r += 1
        dry_var = tk.BooleanVar(value=bool(self.cfg.get("dry_run", True)))
        ttk.Checkbutton(col_left, text="Modo simulação", variable=dry_var).grid(
            row=r, column=0, columnspan=2, sticky="w", **pad)
        self.dry_run_var = dry_var
        r += 1

        r = 0
        ttk.Label(col_right, text="Notificações", style="Header.TLabel").grid(row=r, column=0, columnspan=2, sticky="w", pady=(0, 4)); r += 1
        add_field(col_right, "🔊 Som ao operar", "notify_sound", r, checkbox=True); r += 1
        add_field(col_right, "💬 Notificar no Discord", "notify_discord", r, checkbox=True); r += 1
        add_field(col_right, "Discord Webhook URL", "discord_webhook_url", r, width=26); r += 1

        # ---------- Controles ----------
        btn_frame = ttk.Frame(root, padding=(14, 0))
        btn_frame.pack(fill="x")
        ttk.Button(btn_frame, text="Salvar", command=self.save).pack(side="left", padx=(0, 4), pady=2)
        self.start_btn = ttk.Button(btn_frame, text="▶  Iniciar bot", style="Accent.TButton", command=self.start_bot)
        self.start_btn.pack(side="left", padx=4, pady=2)
        self.stop_btn = ttk.Button(btn_frame, text="■  Parar bot", command=self.stop_bot, state="disabled")
        self.stop_btn.pack(side="left", padx=4, pady=2)
        ttk.Button(btn_frame, text="↺ Resetar", command=self.reset_state).pack(side="left", padx=4, pady=2)

        # ---------- Log recolhível ----------
        self.log_toggle_btn = ttk.Button(root, text="▶  Mostrar log", style="Link.TButton", command=self.toggle_log)
        self.log_toggle_btn.pack(anchor="w", padx=14, pady=(4, 0))

        self.log_container = ttk.Frame(root, padding=(14, 4, 14, 10))
        self.log_text = tk.Text(self.log_container, height=10, state="disabled", bg="#0b0d12", fg=COLOR_ACCENT,
                                  insertbackground=COLOR_ACCENT, font=("Consolas", 9), relief="flat",
                                  highlightthickness=1, highlightbackground=COLOR_BORDER)
        self.log_text.pack(fill="both", expand=True)
        # log_container começa NÃO empacotado (escondido por padrão)

        self._update_key_btn()
        self.refresh_status()
        self.load_token_list()
        self.refresh_history()

        # Ajusta a janela pro tamanho exato do conteúdo (com o log escondido),
        # em vez de um tamanho fixo que podia cortar campos.
        self.root.update_idletasks()
        w = self.root.winfo_reqwidth()
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}")

    # ---------------------------------------------------------------
    def _setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(".", background=COLOR_BG, foreground=COLOR_TEXT, font=("Segoe UI", 10))
        style.configure("TFrame", background=COLOR_BG)
        style.configure("Card.TFrame", background=COLOR_PANEL)
        style.configure("TLabelframe", background=COLOR_BG, bordercolor=COLOR_BORDER, relief="solid")
        style.configure("TLabelframe.Label", background=COLOR_BG, foreground=COLOR_MUTED, font=("Segoe UI", 9, "bold"))
        style.configure("TLabel", background=COLOR_BG, foreground=COLOR_TEXT)
        style.configure("Field.TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=("Segoe UI", 9))
        style.configure("CardLabel.TLabel", background=COLOR_PANEL, foreground=COLOR_MUTED, font=("Segoe UI", 8, "bold"))
        style.configure("CardValue.TLabel", background=COLOR_PANEL, foreground=COLOR_ACCENT, font=("Segoe UI", 13, "bold"))
        style.configure("Header.TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=("Segoe UI", 10, "bold"))
        style.configure("Title.TLabel", background=COLOR_BG, foreground=COLOR_TEXT, font=("Segoe UI", 17, "bold"))
        style.configure("Sub.TLabel", background=COLOR_BG, foreground=COLOR_MUTED)
        style.configure("Status.TLabel", background=COLOR_BG, foreground=COLOR_MUTED, font=("Segoe UI", 9))

        style.configure("TButton", background=COLOR_PANEL, foreground=COLOR_TEXT, padding=8,
                         relief="flat", borderwidth=0)
        style.map("TButton", background=[("active", COLOR_BORDER)])
        style.configure("Accent.TButton", background=COLOR_ACCENT, foreground=COLOR_ACCENT_DARK,
                         padding=8, relief="flat", borderwidth=0, font=("Segoe UI", 10, "bold"))
        style.map("Accent.TButton", background=[("active", "#2bb989"), ("disabled", COLOR_BORDER)])
        style.configure("Link.TButton", background=COLOR_BG, foreground=COLOR_MUTED, relief="flat", borderwidth=0)
        style.map("Link.TButton", foreground=[("active", COLOR_ACCENT)], background=[("active", COLOR_BG)])

        style.configure("TEntry", fieldbackground=COLOR_PANEL, foreground=COLOR_TEXT,
                         insertcolor=COLOR_TEXT, bordercolor=COLOR_BORDER, lightcolor=COLOR_BORDER,
                         darkcolor=COLOR_BORDER)
        style.configure("TCheckbutton", background=COLOR_BG, foreground=COLOR_TEXT)
        style.map("TCheckbutton", background=[("active", COLOR_BG)])

        style.configure("TNotebook", background=COLOR_BG, bordercolor=COLOR_BORDER)
        style.configure("TNotebook.Tab", background=COLOR_PANEL, foreground=COLOR_MUTED, padding=(16, 10))
        style.map("TNotebook.Tab", background=[("selected", COLOR_ACCENT)],
                  foreground=[("selected", COLOR_ACCENT_DARK)])

        style.configure("Treeview", background=COLOR_PANEL, fieldbackground=COLOR_PANEL, foreground=COLOR_TEXT,
                         bordercolor=COLOR_BORDER, borderwidth=0, rowheight=24)
        style.configure("Treeview.Heading", background=COLOR_BORDER, foreground=COLOR_TEXT,
                         relief="flat", font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", COLOR_ACCENT)], foreground=[("selected", COLOR_ACCENT_DARK)])
        style.configure("TRadiobutton", background=COLOR_BG, foreground=COLOR_TEXT)
        style.map("TRadiobutton", background=[("active", COLOR_BG)])
        style.configure("TSeparator", background=COLOR_BORDER)

        style.configure("TCombobox", fieldbackground=COLOR_PANEL, background=COLOR_PANEL,
                         foreground=COLOR_TEXT, arrowcolor=COLOR_TEXT, bordercolor=COLOR_BORDER,
                         lightcolor=COLOR_BORDER, darkcolor=COLOR_BORDER, selectbackground=COLOR_PANEL,
                         selectforeground=COLOR_TEXT)
        style.map("TCombobox", fieldbackground=[("readonly", COLOR_PANEL)],
                   foreground=[("readonly", COLOR_TEXT)])
        # A lista suspensa do Combobox e um widget Tk antigo por baixo dos
        # panos e nao segue o ttk.Style -- precisa configurar assim.
        self.root.option_add("*TCombobox*Listbox.background", COLOR_PANEL)
        self.root.option_add("*TCombobox*Listbox.foreground", COLOR_TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", COLOR_ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", COLOR_ACCENT_DARK)

    def _update_key_btn(self):
        if self.pk_var.get().strip():
            self.key_btn.configure(text="🔒  Chave configurada")
        elif KEYSTORE_PATH.exists():
            self.key_btn.configure(text="🔓  Desbloquear carteira salva")
        else:
            self.key_btn.configure(text="🔑  Chave privada")

    def open_key_dialog(self):
        if not self.pk_var.get().strip() and KEYSTORE_PATH.exists():
            self._open_unlock_dialog()
        else:
            self._open_key_entry_dialog()

    def _open_unlock_dialog(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Desbloquear carteira")
        dialog.configure(bg=COLOR_BG)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        pad = {"padx": 14, "pady": 8}
        ttk.Label(dialog, text="Carteira salva neste PC", style="Header.TLabel").pack(anchor="w", **pad)
        ttk.Label(dialog, text="Digite a senha que você definiu para desbloquear.",
                  style="Sub.TLabel", justify="left").pack(anchor="w", padx=14)

        pw_var = tk.StringVar()
        entry = ttk.Entry(dialog, textvariable=pw_var, width=32, show="*")
        entry.pack(padx=14, pady=(10, 4))
        entry.focus_set()
        entry.bind("<Return>", lambda e: do_unlock())

        error_var = tk.StringVar(value="")
        ttk.Label(dialog, textvariable=error_var, foreground="#f87171").pack(anchor="w", padx=14)

        btn_row = ttk.Frame(dialog)
        btn_row.pack(fill="x", padx=14, pady=(10, 14))

        def do_unlock():
            try:
                pk = load_keystore(pw_var.get())
            except Exception:
                error_var.set("Senha incorreta ou arquivo corrompido.")
                return
            self.pk_var.set(pk)
            self._update_key_btn()
            dialog.destroy()
            self.refresh_status()

        def forget():
            if messagebox.askyesno(APP_NAME, "Isso apaga a carteira salva neste PC (não afeta seus fundos, "
                                               "só o atalho de login). Continuar?"):
                delete_keystore()
                dialog.destroy()
                self._open_key_entry_dialog()

        ttk.Button(btn_row, text="Desbloquear", style="Accent.TButton", command=do_unlock).pack(side="left")
        ttk.Button(btn_row, text="Esquecer carteira salva", command=forget).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Cancelar", command=dialog.destroy).pack(side="right")

    def _open_key_entry_dialog(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("Chave privada")
        dialog.configure(bg=COLOR_BG)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        pad = {"padx": 14, "pady": 8}
        ttk.Label(dialog, text="Cole sua chave privada", style="Header.TLabel").pack(anchor="w", **pad)
        ttk.Label(dialog, text="Por padrão fica só em memória enquanto o programa está aberto.",
                  style="Sub.TLabel", justify="left").pack(anchor="w", padx=14)

        entry_var = tk.StringVar(value=self.pk_var.get())
        entry = ttk.Entry(dialog, textvariable=entry_var, width=48, show="*")
        entry.pack(padx=14, pady=(10, 4))
        entry.focus_set()

        show_var = tk.BooleanVar(value=False)
        def toggle_show():
            entry.configure(show="" if show_var.get() else "*")
        ttk.Checkbutton(dialog, text="Mostrar", variable=show_var, command=toggle_show).pack(anchor="w", padx=14)

        ttk.Separator(dialog).pack(fill="x", padx=14, pady=(10, 6))

        remember_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(dialog, text="Lembrar esta chave neste PC (protegida por senha)",
                        variable=remember_var).pack(anchor="w", padx=14)
        pw_frame = ttk.Frame(dialog)
        pw_frame.pack(fill="x", padx=14, pady=(4, 0))
        ttk.Label(pw_frame, text="Senha:").pack(side="left")
        pw_var = tk.StringVar()
        ttk.Entry(pw_frame, textvariable=pw_var, width=24, show="*").pack(side="left", padx=(6, 0))
        ttk.Label(dialog, text="A chave fica criptografada em disco (formato padrão Ethereum) — "
                                "só quem souber a senha consegue abrir.",
                  style="Sub.TLabel", wraplength=340, justify="left").pack(anchor="w", padx=14, pady=(4, 0))

        btn_row = ttk.Frame(dialog)
        btn_row.pack(fill="x", padx=14, pady=(10, 14))

        def do_save():
            pk = entry_var.get().strip()
            if pk and not pk.startswith("0x"):
                pk = "0x" + pk
            if remember_var.get():
                if not re.match(r"^0x[0-9a-fA-F]{64}$", pk):
                    messagebox.showerror(APP_NAME, "Chave privada inválida — não é possível salvar.")
                    return
                if not pw_var.get():
                    messagebox.showerror(APP_NAME, "Defina uma senha para lembrar a chave neste PC.")
                    return
                save_keystore(pk, pw_var.get())
                self.log("Carteira salva neste PC, protegida por senha.")
            self.pk_var.set(pk)
            self._update_key_btn()
            dialog.destroy()
            self.refresh_status()

        def do_clear():
            self.pk_var.set("")
            if KEYSTORE_PATH.exists() and messagebox.askyesno(APP_NAME, "Também apagar a carteira salva neste PC?"):
                delete_keystore()
            self._update_key_btn()
            dialog.destroy()
            self.refresh_status()

        ttk.Button(btn_row, text="Salvar", style="Accent.TButton", command=do_save).pack(side="left")
        ttk.Button(btn_row, text="Limpar", command=do_clear).pack(side="left", padx=6)
        ttk.Button(btn_row, text="Cancelar", command=dialog.destroy).pack(side="right")

    def toggle_log(self):
        self.log_visible = not self.log_visible
        if self.log_visible:
            self.log_container.pack(fill="both", expand=True, padx=0, pady=0)
            self.log_toggle_btn.configure(text="▼  Ocultar log")
        else:
            self.log_container.pack_forget()
            self.log_toggle_btn.configure(text="▶  Mostrar log")

        # Cresce/encolhe a altura da janela pra caber (ou liberar) o log.
        self.root.update_idletasks()
        w = self.root.winfo_width()
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}")

    def log(self, msg):
        def append():
            self.log_text.configure(state="normal")
            ts = datetime.now().strftime("%H:%M:%S")
            self.log_text.insert("end", f"[{ts}] {msg}\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        self.root.after(0, append)

    def collect_config(self):
        cfg = {}
        for k, v in self.vars.items():
            cfg[k] = v.get()
        cfg["dry_run"] = self.dry_run_var.get()
        return cfg

    def save(self):
        cfg = self.collect_config()
        save_config(cfg)
        messagebox.showinfo(APP_NAME, "Configuração salva.")

    def reset_state(self):
        if messagebox.askyesno(APP_NAME, "Zerar os contadores de compra/venda?"):
            save_state({"buy_count": 0, "sell_count": 0, "pending_sell_amount": None})
            self.log("Contadores resetados.")
            self.refresh_status()

    def run_analysis(self):
        symbol = self.vars.get("symbol").get() if "symbol" in self.vars else "CROMx"
        self.analysis_status_var.set("Buscando histórico de trocas...")

        def worker():
            try:
                pair = find_pair(symbol)
                swaps = fetch_recent_swaps(pair["address"], limit=500)
                result = analyze_market(swaps, hours=24)
                self.root.after(0, lambda: self._on_analysis(result))
            except Exception as e:
                self.root.after(0, lambda: self.analysis_status_var.set(f"Erro: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_analysis(self, result):
        self._last_analysis = result
        for item in self.analysis_tree.get_children():
            self.analysis_tree.delete(item)

        if not result:
            self.analysis_status_var.set("Sem trocas nas últimas 24h.")
            self.analysis_summary_var.set("")
            return

        self.analysis_status_var.set("Análise concluída.")
        s = result["suggestion"]
        if s:
            self.analysis_summary_var.set(
                f"{result['total_trades']} trocas nas últimas 24h ({result['buys']} compras, {result['sells']} vendas)  ·  "
                f"Preço: mín ${s['min']:.6f}  ·  méd ${s['avg']:.6f}  ·  máx ${s['max']:.6f}  ·  atual ${s['current']:.6f}\n"
                f"Sugestão: comprar perto de ${s['buy_target']:.6f} (faixa baixa recente)  ·  "
                f"vender perto de ${s['sell_target']:.6f} (faixa alta recente)"
            )
        else:
            self.analysis_summary_var.set(f"{result['total_trades']} trocas nas últimas 24h, sem dado de preço suficiente.")

        for c in result["bot_candidates"]:
            self.analysis_tree.insert("", "end", values=(
                c["address"], c["trades"],
                f"${c['min_price']:.6f}" if c["min_price"] else "—",
                f"${c['avg_price']:.6f}" if c["avg_price"] else "—",
                f"${c['max_price']:.6f}" if c["max_price"] else "—",
            ))

        if not result["bot_candidates"]:
            self.analysis_status_var.set("Análise concluída — nenhuma carteira com padrão repetitivo detectada.")

    def apply_buy_suggestion(self):
        if not self._last_analysis or not self._last_analysis.get("suggestion"):
            messagebox.showinfo(APP_NAME, "Rode a análise primeiro.")
            return
        target = self._last_analysis["suggestion"]["buy_target"]
        self.vars["buy_below_usd"].set(f"{target:.6f}")
        messagebox.showinfo(APP_NAME, f"Alvo de compra definido para ${target:.6f} na aba Compra.")

    def apply_sell_suggestion(self):
        if not self._last_analysis or not self._last_analysis.get("suggestion"):
            messagebox.showinfo(APP_NAME, "Rode a análise primeiro.")
            return
        target = self._last_analysis["suggestion"]["sell_target"]
        self.vars["sell_above_usd"].set(f"{target:.6f}")
        messagebox.showinfo(APP_NAME, f"Alvo de venda definido para ${target:.6f} na aba Venda.")

    def refresh_history(self):
        mode = self.history_mode_var.get()
        if mode == "geral":
            self.history_tree.grid_remove()
            self.market_history_tree.grid(row=1, column=0, sticky="nsew")
            self._refresh_market_history()
        else:
            self.market_history_tree.grid_remove()
            self.history_tree.grid(row=1, column=0, sticky="nsew")
            self._refresh_my_history()

    def _refresh_my_history(self):
        history = load_trade_history()
        for item in self.history_tree.get_children():
            self.history_tree.delete(item)

        total_bought_oneusd = total_sold_oneusd = 0.0
        buy_prices = []
        sell_prices = []
        for entry in sorted(history, key=lambda e: e["time"], reverse=True):
            price = entry.get("price")
            price_str = f"${price:.6f}" if price else "—"
            oneusd = entry.get("oneusd")
            oneusd_str = f"{oneusd:.4f}" if oneusd else "—"
            tipo = "🟢 Compra" if entry["type"] == "compra" else "🔴 Venda"
            iid = self.history_tree.insert("", "end", values=(
                entry["time"].replace("T", " "), tipo, f"{entry['amount']:.4f}",
                price_str, oneusd_str, entry.get("mode", "-"),
            ))
            self.history_tree.item(iid, tags=(entry.get("explorer", ""),))

            if entry["type"] == "compra" and oneusd:
                total_bought_oneusd += oneusd
                if price:
                    buy_prices.append(price)
            elif entry["type"] == "venda" and oneusd:
                total_sold_oneusd += oneusd
                if price:
                    sell_prices.append(price)

        summary = f"{len(history)} operação(ões) suas  ·  Comprado: {total_bought_oneusd:.4f} ONEUSD  ·  Vendido: {total_sold_oneusd:.4f} ONEUSD"
        if buy_prices and sell_prices:
            avg_buy = sum(buy_prices) / len(buy_prices)
            avg_sell = sum(sell_prices) / len(sell_prices)
            variacao = ((avg_sell / avg_buy) - 1) * 100 if avg_buy else 0
            summary += f"  ·  Preço médio compra: ${avg_buy:.6f}  ·  venda: ${avg_sell:.6f}  ·  {variacao:+.2f}%"
        self.history_summary_var.set(summary)

    def _refresh_market_history(self):
        symbol = self.vars.get("symbol").get() if "symbol" in self.vars else "CROMx"
        self.history_summary_var.set("Buscando histórico do mercado...")

        def worker():
            try:
                pair = find_pair(symbol)
                swaps = fetch_recent_swaps(pair["address"], limit=200)
                self.root.after(0, lambda: self._populate_market_history(swaps))
            except Exception as e:
                self.root.after(0, lambda: self.history_summary_var.set(f"Erro: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _populate_market_history(self, swaps):
        for item in self.market_history_tree.get_children():
            self.market_history_tree.delete(item)

        swaps_sorted = sorted(swaps, key=lambda s: s.get("block_time", ""), reverse=True)
        for s in swaps_sorted:
            tipo = "🟢 Compra" if s.get("side") == "buy" else "🔴 Venda"
            time_str = (s.get("block_time") or "").replace("T", " ").replace("Z", "")
            addr = s.get("sender", "")
            short_addr = f"{addr[:8]}...{addr[-6:]}" if len(addr) > 16 else addr
            amount = s.get("amount_out") if s.get("side") == "buy" else s.get("amount_in")
            try:
                amount_fmt = f"{float(amount) / 1e18:.4f}" if amount else "—"
            except (TypeError, ValueError):
                amount_fmt = "—"
            price = s.get("price")
            price_str = f"${float(price):.6f}" if price else "—"
            iid = self.market_history_tree.insert("", "end", values=(time_str, tipo, short_addr, amount_fmt, price_str))
            self.market_history_tree.item(iid, tags=(f"https://explorer.onechain.nexus/612055/tx/{s.get('tx_hash', '')}",))

        self.history_summary_var.set(f"{len(swaps_sorted)} trocas recentes de todos os usuários (não só suas)")

    def _open_history_tx(self, event):
        selection = self.history_tree.selection()
        if not selection:
            return
        tags = self.history_tree.item(selection[0], "tags")
        if tags and tags[0]:
            webbrowser.open(tags[0])

    def _open_market_tx(self, event):
        selection = self.market_history_tree.selection()
        if not selection:
            return
        tags = self.market_history_tree.item(selection[0], "tags")
        if tags and tags[0]:
            webbrowser.open(tags[0])

    def load_token_list(self):
        def worker():
            try:
                tokens = fetch_tokens()
                symbols = sorted(t["symbol"] for t in tokens if t.get("list_status") == "listed")
                if not symbols:
                    symbols = sorted(t["symbol"] for t in tokens)
                def apply():
                    self.symbol_combo.configure(values=symbols)
                    self.symbol_combo_sell.configure(values=symbols)
                self.root.after(0, apply)
            except Exception as e:
                self.root.after(0, lambda: self.log(f"!! Não consegui carregar a lista de tokens: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def refresh_status(self):
        """Atualiza saldos e preço (em thread separada), no mesmo intervalo
        configurado para checagem de preço do bot."""
        state = load_state()
        self.status_vars["counts"].set(
            f"Compras: {state.get('buy_count', 0)}   ·   Vendas: {state.get('sell_count', 0)}"
        )

        symbol = self.vars.get("symbol").get() if "symbol" in self.vars else "CROMx"
        self.status_vars["price_label"].set(f"Preço {symbol}")
        self.status_vars["token_label"].set(symbol)
        pk = self.pk_var.get().strip()

        def worker():
            try:
                price, _, _ = get_price_oneusd(symbol)
                self.root.after(0, lambda: self.status_vars["price"].set(f"${price:.6f}"))
            except Exception as e:
                self.root.after(0, lambda: self.log(f"!! Não consegui atualizar preço: {e}"))

            if pk:
                key = pk if pk.startswith("0x") else "0x" + pk
                try:
                    info = get_wallet_balances(key, symbol)
                    def apply():
                        addr = info["address"]
                        self.status_vars["address"].set(f"{addr[:6]}...{addr[-4:]}")
                        self.status_vars["oneusd"].set(f"{info['oneusd']:.4f}")
                        self.status_vars["token"].set(f"{info['token']:.4f}")
                        self.status_vars["cross"].set(f"{info['cross']:.4f}")
                    self.root.after(0, apply)
                except Exception as e:
                    self.root.after(0, lambda: self.log(f"!! Não consegui atualizar saldo: {e}"))
            else:
                self.root.after(0, lambda: self.status_vars["address"].set("— cole a chave privada na aba Geral"))

        threading.Thread(target=worker, daemon=True).start()

        interval_sec = to_int(self.vars.get("poll_seconds").get() if "poll_seconds" in self.vars else "30", 30)
        self.root.after(max(interval_sec, 5) * 1000, self.refresh_status)

    def _get_private_key(self):
        pk = self.pk_var.get().strip()
        if pk and not pk.startswith("0x"):
            pk = "0x" + pk
        if not re.match(r"^0x[0-9a-fA-F]{64}$", pk):
            messagebox.showerror(APP_NAME, "Chave privada inválida ou não configurada (64 caracteres hex).")
            return None
        return pk

    def buy_now(self):
        cfg = self.collect_config()
        try:
            amount = resolve_buy_oneusd_amount(cfg, cfg["symbol"])
        except Exception as e:
            messagebox.showerror(APP_NAME, f"Não foi possível calcular o valor da compra: {e}")
            return
        if not amount:
            messagebox.showerror(APP_NAME, "Preencha 'Gastar por compra (ONEUSD)' antes de comprar agora.")
            return

        if cfg["dry_run"]:
            self.log(f">>> [SIMULAÇÃO] Compra manual: {amount:.6f} ONEUSD de {cfg['symbol']}")
            return

        pk = self._get_private_key()
        if not pk:
            return
        if not messagebox.askyesno("Confirmar compra",
                                    f"Comprar ~{amount:.6f} ONEUSD em {cfg['symbol']} AGORA, com dinheiro real?"):
            return

        def worker():
            try:
                result = do_buy(pk, cfg["symbol"], amount, int(cfg["slippage_bps"]), self.log)
                self.log(f"Compra manual executada: {result}")
                notify_transaction(cfg, f"✅ Compra manual: {result['tokenReceived']:.4f} {cfg['symbol']}\n{result['explorer']}", self.log)
                effective_price = (amount / result["tokenReceived"]) if result["tokenReceived"] else None
                append_trade_history({
                    "time": datetime.now().isoformat(timespec="seconds"), "type": "compra",
                    "symbol": cfg["symbol"], "amount": result["tokenReceived"], "price": effective_price,
                    "oneusd": amount, "txHash": result["txHash"],
                    "explorer": result["explorer"], "mode": "manual",
                })
                self.root.after(0, self.refresh_status); self.root.after(0, self.refresh_history)
            except Exception as e:
                self.log(f"Erro na compra manual: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def sell_now(self):
        cfg = self.collect_config()
        amount = cfg.get("sell_amount_token")
        if not amount or not to_float(amount):
            amount = simpledialog.askstring("Vender agora", f"Quantidade de {cfg['symbol']} para vender:")
            if not amount or not to_float(amount):
                return

        if cfg["dry_run"]:
            self.log(f">>> [SIMULAÇÃO] Venda manual: {amount} {cfg['symbol']}")
            return

        pk = self._get_private_key()
        if not pk:
            return
        if not messagebox.askyesno("Confirmar venda",
                                    f"Vender {amount} {cfg['symbol']} AGORA, com dinheiro real?"):
            return

        def worker():
            try:
                result = do_sell(pk, cfg["symbol"], amount, int(cfg["slippage_bps"]), self.log)
                self.log(f"Venda manual executada: {result}")
                notify_transaction(cfg, f"✅ Venda manual: {amount} {cfg['symbol']}\n{result['explorer']}", self.log)
                net = result.get("oneusdReceivedNet")
                effective_price = (net / to_float(amount)) if net and to_float(amount) else None
                append_trade_history({
                    "time": datetime.now().isoformat(timespec="seconds"), "type": "venda",
                    "symbol": cfg["symbol"], "amount": to_float(amount), "price": effective_price,
                    "oneusd": net, "txHash": result["txHash"],
                    "explorer": result["explorer"], "mode": "manual",
                })
                self.root.after(0, self.refresh_status); self.root.after(0, self.refresh_history)
            except Exception as e:
                self.log(f"Erro na venda manual: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def start_bot(self):
        cfg = self.collect_config()
        pk = self.pk_var.get().strip()
        if pk and not pk.startswith("0x"):
            pk = "0x" + pk
        if not cfg["dry_run"] and not re.match(r"^0x[0-9a-fA-F]{64}$", pk):
            messagebox.showerror(APP_NAME, "Chave privada inválida (64 caracteres hex).")
            return
        if not cfg["buy_enabled"] and not cfg["sell_enabled"]:
            messagebox.showerror(APP_NAME, "Ative compra e/ou venda automática.")
            return
        if cfg["buy_enabled"] and (not cfg["buy_below_usd"] or not cfg["buy_amount_oneusd"]):
            messagebox.showerror(APP_NAME, "Preencha o preço alvo e o valor em ONEUSD para a compra.")
            return
        if cfg["sell_enabled"] and not cfg["sell_use_last_buy"] and (not cfg["sell_above_usd"] or not cfg["sell_amount_token"]):
            messagebox.showerror(APP_NAME, "Preencha o preço alvo e a quantidade do token para a venda.")
            return
        if cfg["sell_enabled"] and cfg["sell_use_last_buy"] and not cfg["sell_above_usd"]:
            messagebox.showerror(APP_NAME, "Preencha o preço alvo de venda.")
            return
        save_config(cfg)
        self.stop_event = threading.Event()
        engine = BotEngine(cfg, pk, self.log, self.stop_event)

        def wrapped_loop():
            engine.loop()
            self.root.after(0, self.refresh_status); self.root.after(0, self.refresh_history)

        self.bot_thread = threading.Thread(target=wrapped_loop, daemon=True)
        self.bot_thread.start()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")

    def stop_bot(self):
        self.stop_event.set()
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")


def main():
    threading.Thread(target=load_remote_fee_config, daemon=True).start()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
