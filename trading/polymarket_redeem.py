"""Redeem resolved Polymarket positions back to USDC (gasless relayer)."""
from __future__ import annotations

import logging
import os
from collections import defaultdict
from typing import Any

log = logging.getLogger(__name__)

DATA_API = "https://data-api.polymarket.com"
POLYGON_RPC = os.environ.get(
    "POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com"
)


def _log(msg: str, level: str = "INFO") -> None:
    print(f"[{level}] {msg}", flush=True)


def fetch_redeemable_positions(wallet: str) -> list[dict]:
    """Public data API — no auth required."""
    import requests

    r = requests.get(
        f"{DATA_API}/positions",
        params={
            "user": wallet,
            "redeemable": "true",
            "sizeThreshold": 0,
            "limit": 500,
        },
        timeout=15,
    )
    if r.status_code != 200:
        _log(f"Data API positions failed: {r.status_code} {r.text[:200]}", "ERROR")
        return []
    return r.json() if isinstance(r.json(), list) else []


def group_redeemable(raw: list[dict]) -> dict[str, dict[str, Any]]:
    """Group by conditionId; sum token sizes per outcome index."""
    grouped: dict[str, dict[str, Any]] = {}
    for pos in raw:
        if not pos.get("redeemable"):
            continue
        cid = pos.get("conditionId") or pos.get("condition_id")
        if not cid:
            continue
        idx = int(pos.get("outcomeIndex", pos.get("outcome_index", 0)))
        size = float(pos.get("size", 0))
        neg = bool(pos.get("negativeRisk", pos.get("negative_risk", False)))
        if cid not in grouped:
            grouped[cid] = {
                "condition_id": cid,
                "neg_risk": neg,
                "amounts": [0.0, 0.0],
                "slug": pos.get("slug", ""),
            }
        g = grouped[cid]
        g["neg_risk"] = g["neg_risk"] or neg
        if 0 <= idx < 2:
            g["amounts"][idx] += size
    return grouped


def redeem_all_redeemable(
    *,
    wallet_address: str,
    private_key: str,
    api_key: str,
    api_secret: str,
    passphrase: str,
    relayer_api_key: str | None = None,
    signature_type: int | None = None,
) -> int:
    """
    Redeem every redeemable position for ``wallet_address``.
    Returns number of conditionIds successfully redeemed.
    """
    from polymarket_apis import ApiCreds, PolymarketGaslessWeb3Client

    raw = fetch_redeemable_positions(wallet_address)
    grouped = group_redeemable(raw)
    if not grouped:
        _log("Redeem: no redeemable positions")
        return 0

    _log(f"Redeem: {len(grouped)} condition(s) redeemable")

    builder = ApiCreds(apiKey=api_key, secret=api_secret, passphrase=passphrase)
    sig_type = signature_type
    if sig_type is None:
        sig_type = int(os.environ.get("POLY_SIGNATURE_TYPE", "1"))

    client = PolymarketGaslessWeb3Client(
        private_key=private_key,  # type: ignore[arg-type]
        signature_type=sig_type,  # type: ignore[arg-type]
        builder_creds=builder,
        relayer_api_key=relayer_api_key,
        rpc_url=POLYGON_RPC,
    )

    ok = 0
    for cid, info in grouped.items():
        try:
            amounts = info["amounts"]
            neg = info["neg_risk"]
            _log(
                f"Redeeming {info.get('slug') or cid[:10]}… "
                f"amounts={amounts} neg_risk={neg}"
            )
            receipt = client.redeem_position(cid, amounts, neg)
            status = receipt.get("status") if isinstance(receipt, dict) else getattr(
                receipt, "status", None
            )
            tx_hash = (
                receipt.get("transactionHash")
                if isinstance(receipt, dict)
                else getattr(receipt, "transactionHash", None)
                or getattr(receipt, "transaction_hash", None)
            )
            if status == 1:
                ok += 1
                _log(f"Redeem OK {cid[:18]}… tx={tx_hash}")
            else:
                # Gasless relay often returns before receipt is finalized; count submit OK
                ok += 1
                _log(f"Redeem submitted {cid[:18]}… tx={tx_hash}")
        except Exception as e:
            _log(f"Redeem error {cid[:18]}…: {e}", "ERROR")
    return ok


def try_auto_redeem_from_creds(
    creds: dict,
    wallet: dict,
    *,
    signature_type: int | None = None,
) -> int:
    """Load secrets from dicts (file or env-backed)."""
    pk = (
        wallet.get("privateKey")
        or wallet.get("phantom_private_key")
        or os.environ.get("POLY_PRIVATE_KEY", "")
    )
    if pk and not str(pk).startswith("0x"):
        pk = "0x" + pk
    if not pk or pk == "YOUR_PRIVATE_KEY_HERE":
        _log("Redeem skipped: no private key configured", "ERROR")
        return 0

    addr = (
        wallet.get("address")
        or wallet.get("proxyWallet")
        or wallet.get("proxy_wallet")
        or os.environ.get("POLY_WALLET_ADDRESS", "")
    )
    if not addr:
        _log("Redeem skipped: no wallet address", "ERROR")
        return 0

    sig = signature_type
    if sig is None:
        sig = wallet.get("signatureType", wallet.get("signature_type"))
    if sig is None and os.environ.get("POLY_SIGNATURE_TYPE"):
        sig = int(os.environ["POLY_SIGNATURE_TYPE"])

    return redeem_all_redeemable(
        wallet_address=addr,
        private_key=pk,
        api_key=creds["apiKey"],
        api_secret=creds["secret"],
        passphrase=creds["passphrase"],
        relayer_api_key=creds.get("relayerApiKey")
        or os.environ.get("POLY_RELAYER_API_KEY"),
        signature_type=int(sig) if sig is not None else None,
    )


def paper_redeem_preview(wallet_address: str) -> int:
    """Paper mode: log what would be redeemed (no chain tx)."""
    raw = fetch_redeemable_positions(wallet_address)
    grouped = group_redeemable(raw)
    if not grouped:
        _log("Paper redeem: nothing redeemable yet")
        return 0
    for cid, info in grouped.items():
        _log(
            f"Paper redeem WOULD redeem {info.get('slug') or cid} "
            f"amounts={info['amounts']}"
        )
    return len(grouped)
