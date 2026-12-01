"""微信 CDN 媒体下载与解密。

对齐 openclaw-weixin 官方实现:
    - src/cdn/pic-decrypt.ts   (parseAesKey / downloadAndDecryptBuffer)
    - src/cdn/aes-ecb.ts       (AES-128-ECB + PKCS7)
    - src/cdn/cdn-url.ts       (buildCdnDownloadUrl)

入站图片流程:
    MessageItem.image_item → media(CDNMedia) / image_item.aeskey
    → 下载密文（full_url 优先，否则 cdn_base_url 拼接）
    → 有 AES key 则解密，无则明文
    → 返回图片原始字节
"""

from __future__ import annotations

import base64
import binascii
import logging
import urllib.parse

from crescent.channels.inbound_media import download_bytes, normalize_url

logger = logging.getLogger(__name__)


def parse_aes_key(aes_key_b64: str) -> bytes:
    """解析 CDNMedia.aes_key（base64）为 16 字节 AES 密钥。

    两种编码（对齐官方 parseAesKey）:
      - base64(raw 16 字节)            → 图片（media 字段）
      - base64(16 字节的 hex 字符串)    → 需再 hex 解码
    """
    decoded = base64.b64decode(aes_key_b64)
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        try:
            hex_str = decoded.decode("ascii")
            return bytes.fromhex(hex_str)
        except (UnicodeDecodeError, ValueError):
            pass
    raise ValueError(
        f"aes_key 必须是 base64(16 字节) 或 base64(32 位 hex)，实际解码后 {len(decoded)} 字节"
    )


def aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    """AES-128-ECB 解密并去除 PKCS7 padding（iLink CDN 协议约定）。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    if not padded:
        raise ValueError("解密结果为空")
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 16:
        raise ValueError(f"PKCS7 padding 非法: {pad_len}")
    return padded[:-pad_len]


def aes_ecb_padded_size(plaintext_size: int) -> int:
    """AES-128-ECB + PKCS7 补齐后的密文大小（对齐官方 aesEcbPaddedSize）。"""
    return (plaintext_size // 16 + 1) * 16


def aes_ecb_encrypt(plaintext: bytes, key: bytes) -> bytes:
    """AES-128-ECB 加密（PKCS7 padding，对齐官方 encryptAesEcb）。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(padded) + encryptor.finalize()


def build_upload_url(upload_param: str, filekey: str, cdn_base_url: str) -> str:
    """拼接 CDN 上传 URL（对齐官方 buildCdnUploadUrl）。"""
    return (
        f"{cdn_base_url}/upload?encrypted_query_param="
        f"{urllib.parse.quote(upload_param, safe='')}"
        f"&filekey={urllib.parse.quote(filekey, safe='')}"
    )


def build_download_url(encrypt_query_param: str, cdn_base_url: str) -> str:
    """拼接 CDN 下载 URL（对齐官方 buildCdnDownloadUrl）。"""
    return (
        f"{cdn_base_url}/download?encrypted_query_param="
        f"{urllib.parse.quote(encrypt_query_param, safe='')}"
    )


async def download_image(
    item: dict,
    cdn_base_url: str,
    *,
    max_bytes: int | None = None,
) -> bytes:
    """下载（并按需解密）单个微信图片 item，返回图片原始字节。

    Args:
        item: normalize 阶段提取的 dict，键:
            - full_url / encrypt_query_param: 下载地址（full_url 优先）
            - aes_key: media.aes_key（base64）
            - image_aeskey: image_item.aeskey（hex，优先于 aes_key）
        cdn_base_url: CDN 基础地址（无 full_url 时拼接用）。
        max_bytes: 大小上限（None 用默认）。

    Raises:
        ValueError: 无可用下载地址 / key 非法 / 解密失败。
        httpx.HTTPStatusError: CDN 返回错误状态。
    """
    full_url = (item.get("full_url") or "").strip()
    eqp = (item.get("encrypt_query_param") or "").strip()
    if full_url:
        url = normalize_url(full_url)
    elif eqp:
        url = build_download_url(eqp, cdn_base_url)
    else:
        raise ValueError("图片 item 无 full_url 且无 encrypt_query_param，无法下载")

    kwargs = {"max_bytes": max_bytes} if max_bytes else {}
    data = await download_bytes(url, **kwargs)

    # AES key: image_item.aeskey（hex）优先于 media.aes_key（base64）
    image_aeskey = (item.get("image_aeskey") or "").strip()
    key: bytes | None = None
    if image_aeskey:
        try:
            key = binascii.unhexlify(image_aeskey)
        except (binascii.Error, ValueError) as e:
            raise ValueError(f"image_item.aeskey 非合法 hex: {e}") from e
    elif item.get("aes_key"):
        key = parse_aes_key(item["aes_key"])

    if key is None:
        logger.debug("图片无 AES key，按明文下载: url=%s", url)
        return data
    return aes_ecb_decrypt(data, key)


async def download_file(
    item: dict,
    cdn_base_url: str,
    *,
    max_bytes: int | None = None,
) -> bytes:
    """下载并解密单个微信文件/语音 item，返回原始字节。

    文件与语音的下载要求相同（对齐官方 media-download.ts FILE/VOICE 分支）：
    必须携带 media.aes_key 才可下载解密，缺失时视为不可下载（抛 ValueError，
    由调用方降级为"接收失败"提示）。

    Args:
        item: normalize 阶段提取的 dict，键:
            - full_url / encrypt_query_param: 下载地址（full_url 优先）
            - aes_key: file_item.media.aes_key（base64，parse_aes_key 双格式兼容）
        cdn_base_url: CDN 基础地址（无 full_url 时拼接用）。
        max_bytes: 大小上限（None 用默认）。

    Raises:
        ValueError: 无下载地址 / 缺 aes_key / key 非法 / 解密失败。
        httpx.HTTPStatusError: CDN 返回错误状态。
    """
    full_url = (item.get("full_url") or "").strip()
    eqp = (item.get("encrypt_query_param") or "").strip()
    if full_url:
        url = normalize_url(full_url)
    elif eqp:
        url = build_download_url(eqp, cdn_base_url)
    else:
        raise ValueError("文件 item 无 full_url 且无 encrypt_query_param，无法下载")

    aes_key_b64 = (item.get("aes_key") or "").strip()
    if not aes_key_b64:
        raise ValueError("文件 item 缺少 media.aes_key，无法解密")

    kwargs = {"max_bytes": max_bytes} if max_bytes else {}
    data = await download_bytes(url, **kwargs)
    return aes_ecb_decrypt(data, parse_aes_key(aes_key_b64))
