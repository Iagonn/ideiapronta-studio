#!/usr/bin/env python3
"""
Gerador 100% gratuito de Pix Copia e Cola (padrão EMV BR Code do Banco Central)
com cálculo exato de CRC16-CCITT (0xFFFF). Zero taxa de gateway!
"""

import unicodedata


def _clean_ascii(text: str, max_len: int) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    only_ascii = "".join(c for c in nfkd if not unicodedata.combining(c) and 32 <= ord(c) <= 126)
    return only_ascii.strip()[:max_len]


def _tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def _crc16_ccitt(payload: str) -> str:
    crc = 0xFFFF
    for ch in payload.encode("utf-8"):
        crc ^= ch << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def generate_pix_brcode(pix_key: str, receiver_name: str, city: str, amount: float = 0.0, txid: str = "***") -> str:
    key = (pix_key or "").strip()
    if not key:
        return ""
    name = _clean_ascii(receiver_name or "STUDIO DIGITAL", 25) or "STUDIO DIGITAL"
    cty = _clean_ascii(city or "SAO PAULO", 15) or "SAO PAULO"
    tx = _clean_ascii(txid or "***", 25).replace(" ", "") or "***"

    merchant_account = _tlv("00", "BR.GOV.BCB.PIX") + _tlv("01", key)
    parts = [
        _tlv("00", "01"),
        _tlv("26", merchant_account),
        _tlv("52", "0000"),
        _tlv("53", "986"),
    ]
    if amount and amount > 0:
        parts.append(_tlv("54", f"{float(amount):.2f}"))
    parts.extend([
        _tlv("58", "BR"),
        _tlv("59", name),
        _tlv("60", cty),
        _tlv("62", _tlv("05", tx)),
    ])
    payload = "".join(parts) + "6304"
    return payload + _crc16_ccitt(payload)
