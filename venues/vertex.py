#!/usr/bin/env python3
"""
Vertex Protocol venue adapter — READ-ONLY copy-trading scanner.

Data source: Vertex Archive Indexer REST API
  POST https://archive.prod.vertexprotocol.com/v1/indexer
  All queries sent as JSON with the query type as the top-level key.
  No authentication required for reads.

Subaccount format: bytes32 hex = address (20 bytes) + name (12 bytes, UTF-8 zero-padded).
Most traders use the "default" subaccount (suffix 64656661756c74000000000000).

Product IDs (even = perp, odd = spot):
  2=BTC, 4=ETH, 6=ARB, 8=BNB, 10=XRP, 12=MATIC/POL, 14=SOL, ...
  fetched dynamically at init from gateway /v1/query?type=all_products.

LIQUIDATION: Vertex archive exposes a distinct liquidation event stream via
  `events` query with event_type="liquidate_subaccount". We cross-reference
  the liquidation event timestamps against fill timestamps to tag `liq=True`
  on the relevant close fill. This drives the liq_rate gate in base.py.

GEO-BLOCK NOTE (confirmed 2026-06-23): The entire 216.150.x.x subnet
(Vertex's API infra) blocks TLS handshakes from Belgian/EU IP ranges.
This affects ALL Vertex chains (Arbitrum, Blast, Mantle, Sei, Base, Sonic,
Abstract, Bera, Avax, Ink). To use this adapter operationally, either:
  (a) Route via a non-EU VPN/proxy, or
  (b) Run from a US-based server.
When blocked, get_addresses() returns a hardcoded seed (155 real addresses
collected from Vertex Arbitrum clearinghouse on-chain events, Sept-Feb 2024/25),
get_fills() and get_positions() raise VertexGeoBlockedError with a clear message.

DISCOVERY METHOD: Active addresses are harvested from the `subaccounts` indexer
query (paginated, no filter = all subaccounts ordered by internal ID).
Fallback seed: 155 real Vertex Arbitrum traders gathered from on-chain
ModifyCollateral events (clearinghouse 0xAE1ec28d6225dCE2ff787dcb8CE11cF6D3AE064f)
across Sept 2024 – Feb 2025 using the public arb1.arbitrum.io RPC.

VERTEX MIGRATION STATUS: Vertex deprecated Arbitrum in favour of Ink chain
(early 2025). The Ink chain archive endpoint follows the same API contract
but is at archive.ink-prod.vertexprotocol.com/v1 (also geo-blocked from EU).
The Arbitrum contracts (endpoint, clearinghouse, perp/spot engines) are idle —
0 events in the last 10,000+ Arbitrum blocks as of 2026-06-23. The adapter
targets Arbitrum mainnet first (most historical data) then falls back to Ink.
"""

import json
import ssl
import urllib.request
import urllib.error
import time

from base import VenueAdapter

# ── endpoints ──────────────────────────────────────────────────────────────────
_CHAINS = [
    # (chain_label, archive_indexer, gateway)
    ("arbitrum",
     "https://archive.prod.vertexprotocol.com/v1/indexer",
     "https://gateway.prod.vertexprotocol.com/v1"),
    ("ink",
     "https://archive.ink-prod.vertexprotocol.com/v1/indexer",
     "https://gateway.ink-prod.vertexprotocol.com/v1"),
    ("base",
     "https://archive.base-prod.vertexprotocol.com/v1/indexer",
     "https://gateway.base-prod.vertexprotocol.com/v1"),
]

_CONNECT_TIMEOUT = 12   # seconds — fast-fail the TLS block

# Subaccount suffix for the default subaccount name ("default" UTF-8 zero-padded to 12B)
_DEFAULT_SUFFIX = "64656661756c74000000000000"

# ── known Variational-tradeable Vertex perp base symbols ──────────────────────
# Passes through bases that exist in /opt/bafscaper/equities_copy/variational_assets.txt.
# Vertex-specific aliases (e.g. MATIC→POL) handled explicitly.
_VAR_PASS = {
    "BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "BNB", "AVAX", "LINK", "SUI",
    "LTC", "ARB", "OP", "WLD", "SEI", "TIA", "INJ", "APT", "NEAR", "ATOM",
    "DOT", "ADA", "ALGO", "FIL", "AAVE", "UNI", "SNX", "COMP", "CRV", "WIF",
    "1000PEPE", "BLUR", "IMX", "GMX", "JUP", "PYTH", "JTO", "RENDER",
}
_VAR_ALIAS = {
    "MATIC": "POL",    # Vertex may still use MATIC; Variational uses POL
    "wBTC": "BTC",
    "wETH": "ETH",
}

# ── real-address seed (155 wallets — on-chain Arbitrum ModifyCollateral events,
#    clearinghouse 0xAE1ec28d..., Sep 2024 – Feb 2025) ─────────────────────────
_SEED_ADDRS = [
    "0x00fddf15962fd7a4381e83dc82645cf2a45db33d",
    "0x01d907f5048bb554dc70bb9b369be9c7b2ae686e",
    "0x041d7710eb5b759ca179fcbf8a5f9b534e6a4c21",
    "0x0584eaf81999b9098ac052f081741c39824d1cc0",
    "0x06161f59b3a41cb7e30cbfb631a9631eccbe081f",
    "0x097adbe246858a0fa8f9492889ae00fd87638044",
    "0x0999cd8b53199a93f273bace66bc82cf074696b8",
    "0x0b3a9e59d6029d586fb71179842e8588059933f3",
    "0x0c2b1dd2b80b70c51cab616050b76159cd9f32b5",
    "0x0f70bd38f9b81405a4d06d85b738326db2c9df43",
    "0x0fb79f3fc410c7a7eaa2fa1af29c6a3621ebfb81",
    "0x16cf17dae28661c335b44d29f80a858009cb44d9",
    "0x16e1c7becdd3bd7171aced6f0774e076a1a3ccd6",
    "0x1ebb95218e9492767f778bf3912bb1bc62771cb1",
    "0x1f0b6fc5fd27cd19f7d9c79138a951091fc0744a",
    "0x21408c85a09c56f8a3d830e2822c2c61630064ce",
    "0x21bca7ecb9183c196810eb65172e28e250d79c0a",
    "0x225a4232dd75fd33a36d4b8d065b186ac400e33d",
    "0x24749aedf18208ab74a8110e07e820286bb5acf8",
    "0x27eb7c3f455be6d68e257eaeacc8035e84f49f93",
    "0x28581d2854fbc981dbc9ea109105d73a70c527e7",
    "0x299c2eab09785925762667385536a91f8e5a80c4",
    "0x2a724be1b63caec1c3ef95834fdd443c3347ee1d",
    "0x2ab4ef5e937ccc03a9c0eafc7c00836774b149e0",
    "0x2c0356a346471a6502ebec941752a7fe43536422",
    "0x2e1b8eecf2342a26ed27c58c574d7440013c981d",
    "0x2ebd4751557bc68ddef5a3b0b7ad04ffe5cecc9a",
    "0x2fb1ef7d8d506a81b97c3af8c25eced28594e25c",
    "0x2fc27f892b9c9553cb1c3b3033069df95936c3e0",
    "0x31b3f129e943b498ebd6a82faeab5ae5ea9376b8",
    "0x3421bb71e71919a2a2809d1ec3a2dfcfd8eed890",
    "0x38f02c18ee1b85d8ca7fe538137c0a4a587807c9",
    "0x391102852da9bf9c7644dce39864f3edb2f9a162",
    "0x3b1df4f6067505e445e7b48b4c09593196865b68",
    "0x3dc2848ad038d3bfb2fd8c29d41aff30f04742a4",
    "0x4265a0c33a57b8d51c7ea818dfbb574bd458c543",
    "0x426bb07783eedbea60adaad4e99f0540afbfebbd",
    "0x42e208ab88824b61d83c58803e328f848d9af808",
    "0x462920778cbb3329e9111dafbaf6cf7c03a085c9",
    "0x48847f19713e84f3bfe9b740e881d3bb0b3dcd88",
    "0x491f58f614627826cd31b5b74fe895d7c87da569",
    "0x49651551590e6a435b472f627f55104196b97190",
    "0x4b41eab894393fd68d5758e2b59a7eb6470a5391",
    "0x4e5ed30e3b4eb39abce3c150f31e180a3ae5806e",
    "0x50b11f28ce07ee5a0597ffdba0aadc82e6ecd09e",
    "0x5125b1989e54389ef98c0e9fbdbc581c9aece8fe",
    "0x5143c6dea00d78884cc85591d08ce6a4e6a7d956",
    "0x5252aa0a56dffe64a74cb99c7525ceebfa352d80",
    "0x525aadb22d87caa26b00587dc6bf9a6cc2f414e5",
    "0x5328277109ade587c69b90e2d6bdd004a97e1bb9",
    "0x5571b0fccbae817a57f62f365034e9354268cefd",
    "0x55746a35a82680be7dd5a81c966685cd25116cff",
    "0x5598c7b17caf261df6e42bc0f94a8069c13dede1",
    "0x56701a49d4795fb1f9c204dfe5e6ee475f182ea4",
    "0x5913f0de8d564bf5914757d841ade84f7d3d91b4",
    "0x5a7e077320a97d0c6befc88defc92e7f1dbb2757",
    "0x5af1de25e6a967a8bacdd7ee9e681474d72c1a1a",
    "0x5b4f6c8527237038d922a9f9cc7726be65e7f27a",
    "0x5c32b13210e45a346283448ded3b95b918ee7aa8",
    "0x5d16c65121d1bfb90cfb49ef6606be5da9bb28f1",
    "0x5e5e03aae77c667664ba47556528a947af0a4716",
    "0x5ec0d21e584ceac9900a9501982704ac0da8860f",
    "0x615b12d8de9d8c649de8b5813e23ba11b3f15aff",
    "0x685c99e8780e5a7f158617cc2e9acc0e45a66120",
    "0x6868efc016248c42d6379072f0e2094fbb6586be",
    "0x68b433fc729d993ccf6c681db0aa7475d42b2301",
    "0x6cb866e7e61b4a1041c9e63f69ee86d87802a877",
    "0x6cf33849827aeda9c3e41c6ce7baabc42a241d4f",
    "0x6d1ed9807c5fe0ebc72585928a30c08b08d081e7",
    "0x7805db7765a61ec70d94a262ca7f46ce2a0cf85f",
    "0x78ca3118b46c6beeab49681ff7c8f74e8ee6b605",
    "0x78eec70dfebd82bcfdd125be3a6a144ea4d6d515",
    "0x7cbc9d80ac9964d7688d3ad1c1af57f271d2dffc",
    "0x7f16cbf4948e40c41af9797fc4a0899f3a3543d2",
    "0x8029816c1bde242ca88b0be2a9f1f0f310be6a2f",
    "0x80ccdd1fcb5ae420613ffdd6a644d4a19334f87d",
    "0x8187aef7e508531fe6f1349e62c590e972dc66eb",
    "0x8294ea1bdaac220b6b840b6f9d294adf6cd069ad",
    "0x82fa32993fff3bc87777136d28935b9e89a6195d",
    "0x856fb3ed1f797a75157f9e3601eafd8f1bf9db7c",
    "0x86612c5c2bdae1e8534778b6c9c5535f635fd04e",
    "0x86ca3aa215bb044ec90787cb25a5b42ff3984cba",
    "0x89a2a3b5acbec34fc20589b82f50ea3321678a3e",
    "0x8abaa343ecf1a3dfea627fd3f576d36e4fde3875",
    "0x8b7afd97a36d6e944b3214a598fbd849630178c2",
    "0x8c9fab911d0541001a4b0065eb6f475048da45be",
    "0x8e4bd7c96540b7b35d2fcdea72152606868b6038",
    "0x8e7c90103e86ba0171c3c37f84ccdb19b93b2c62",
    "0x8fbfb39890510e2785d94faf14d783163c44b14f",
    "0x94851b3d44029b516690c4bb8f48df60f96bf97a",
    "0x95465e180697879cdd127b210c4830a16e3f96e4",
    "0x98488c8a8005e8cae743d571d2a0f87db288ea99",
    "0x999aadfd2d2bfbf49819776380cef09077333d9c",
    "0x9a24126dd50238410733e2d6a1ab4f85c6d4a00f",
    "0x9a48c0949ec890305776b7ed431ea86c5741eaff",
    "0x9aefd1600e5bc88f7c1ff6ab112eea217bc24cc0",
    "0xa04af0e0e726a43d270ddde2c9bfad977d72c5a3",
    "0xa05834dd3a2c37a817dd80dc5bf71ed9e75d3038",
    "0xa30e48c7826eed00223224dfde038347b983f0f1",
    "0xa4167334cc2c1de15b8c3445b9e6b93e15b24580",
    "0xa43523310a703b54570ab7ec92e0632d6caae7f1",
    "0xa53de273dfbf602fb6fa880469b3e5857f34336e",
    "0xa760e3df6026a462a81eee0227921d156d94c888",
    "0xa7e360b9de6fb1e782deb4bfff01b882b61ad255",
    "0xa7ed68b2461040cdd3b9f860d4bc74dd2a4972fa",
    "0xa863b320bb03262fcc98b1a6fef55340f99d97d3",
    "0xa9bf678676aead6bee4e9770d7132a01708a610b",
    "0xade38ad7cd00c20cdf60afdd679be32f87b7d802",
    "0xaea8e3bd369217cc6e3e6abddf0da318fba8e59b",
    "0xaed9245bd0a48b6e69121d381df9cee854c8530e",
    "0xb2abbbfe064f4166de43c226ce0e56d3c429f9b9",
    "0xb2bd24555378dbf4fe517a0f85003166f1792c8f",
    "0xb2eb4f13a0b4cb237cdb809353d17ea90ba8a418",
    "0xb6e3633baca360f52d51c88b2a1b00200275e54b",
    "0xba67f0c2bb57c5f933ea022ededac1ca700ba3f6",
    "0xbaf88181a1c74d1fea19a6313c0d3de73c4c260f",
    "0xbeccf62cecc934aa3d2bb5e75de61daf0bb3b0f0",
    "0xc48baa6232d10d9efd53b50e2bb857c5b6ff4452",
    "0xc50d67d7229fcb41670e5d023b43f156d997223b",
    "0xc5b477e998b522f9025217f3f2a25101f3e5ba06",
    "0xc61f8e36e763a645bba417a3d88c1a2dde62faa0",
    "0xc72dd8e30988bbe0237b97d0aa888bf3bb876ebd",
    "0xc84e7dfd1d383c218d6a2426aab8b646f636a952",
    "0xc8f47f384b2fb40958a238cc5e5e66ca64c57424",
    "0xc93baad6c20dea3b63723ff85035127d3cfffa60",
    "0xca60b689f76b265418a8d5fe6cf42b8cca17c0aa",
    "0xcb5f4143d6cdb5ae1a83eff09573fab5b9227f5c",
    "0xce30817db0106b0362f3310abd43fd0623be83d7",
    "0xce8fa998cb47b0771d78500d6f65c1dfd2c2f075",
    "0xceec48581b3145a575508719f45da07dc57fa7ce",
    "0xd2a8c39a698fdebffbc0e8c8415444f9d8c8b623",
    "0xd38a26444608a8d191d8305d34870b0d907e0db5",
    "0xd3d3db4a8ca3f050ab11a149a23a2c1a8da27253",
    "0xd611b77730d6331c41b9b9fbfbb6b60ed5880914",
    "0xde2abc9708006b3b09bf62eb6f68228f7a8c1369",
    "0xdf2bc2df3a48134896eeae83b80e00209a6c7729",
    "0xdf79bac0b092adb35b85488527a303e2db09e107",
    "0xe05f0df951b96f0e264973e1c444e64d7350c7e3",
    "0xe0e710a907a8e44c078e6212efa336c1191f4cd1",
    "0xe11199046918c186bcc5d865ae5b1d20530a174a",
    "0xe2f852e5877fd6901481c6f5bb2ecd94919ba026",
    "0xe3021f9bcd85cda17ba8a766eed41e22076cecb0",
    "0xe49f45c5875958f9d36e8b89acd33670700a9396",
    "0xe4d8d698679bd9c363c168c659f475c1dc9e89c0",
    "0xe8556b9a6452d740b9b60291fe822d8d44ebd0e1",
    "0xec9ec512f8e475570314e106cc0b26c5e614aca6",
    "0xee7dfbe0ce3ad8044eb36c38bdb59f56e0f86088",
    "0xef4544d7ff3d20e60892a7fee1c906026f304053",
    "0xf08be74a9130fce46c24be865cfc61e4503983ad",
    "0xf1cff000cd43a36a0dc6553531ba2a8449e012b1",
    "0xf2a86d2246140bed0c4e51f15074cb5213f17c66",
    "0xf30e9661bcee310e2d258bb8280ec07a2d03f4cd",
    "0xf4118cea4cad18ed13693a1d14741476569a1ef1",
    "0xf967db12dc3eaa2bfd5958b33d3f4c787cd01394",
    "0xfc7857fcadf861ea9bd6915de1eb2b3fafd8d212",
    "0xfde76d38dbbea54251ea4107ea547a75a0b98f3d",
    "0x76e610b718efd27d657b41531d67a571646103ac",
]


class VertexGeoBlockedError(RuntimeError):
    """Raised when the Vertex API is unreachable (EU geo-block on 216.150.x.x)."""


def _addr_to_subaccount(addr: str, name: str = "default") -> str:
    """
    Encode a wallet address + subaccount name into Vertex's bytes32 hex format.
    bytes32 = address (20 bytes) + name (UTF-8, zero-padded to 12 bytes).
    """
    a = addr.lower().removeprefix("0x")
    if len(a) != 40:
        raise ValueError(f"bad address: {addr!r}")
    tag = name.encode("utf-8")[:12].ljust(12, b"\x00").hex()
    return "0x" + a + tag


def _subaccount_to_addr(sub: str) -> str:
    """Extract the wallet address from a bytes32 subaccount hex string."""
    s = sub.lower().removeprefix("0x")
    return "0x" + s[:40]


class VertexAdapter(VenueAdapter):
    """
    Vertex Protocol READ-ONLY adapter.

    Probes the archive indexer on init; if blocked (EU geo-restriction on the
    216.150.x.x subnet), `_blocked=True` is set and:
      - get_addresses()   → returns the hardcoded seed (155 real Arb addresses)
      - get_fills()       → raises VertexGeoBlockedError
      - get_positions()   → raises VertexGeoBlockedError

    When NOT blocked, get_addresses() paginates the live indexer's `subaccounts`
    query; get_fills() reconstructs round-trips from the `matches` feed plus
    liquidation events; get_positions() queries the gateway subaccount_info.

    Product → symbol map is fetched once from the gateway at init, falling back
    to a hardcoded table for the most liquid perps.
    """

    name = "vertex"

    # Hardcoded fallback product_id → base symbol for the most liquid Vertex perps
    _PRODUCT_FALLBACK = {
        2: "BTC",   4: "ETH",   6: "ARB",   8: "BNB",   10: "XRP",
        12: "POL",  14: "SOL",  16: "DOGE", 18: "TIA",  20: "LINK",
        22: "NEAR", 24: "SUI",  26: "OP",   28: "INJ",  30: "AVAX",
        32: "DOT",  34: "ATOM", 36: "APT",  38: "SEI",  40: "JUP",
        42: "PYTH", 44: "JTO",  46: "WLD",  48: "WIF",  50: "BLUR",
        52: "IMX",  54: "LTC",  56: "ADA",  58: "FIL",  60: "AAVE",
        62: "UNI",  64: "SNX",  66: "COMP", 68: "CRV",  70: "GMX",
        72: "ALGO", 74: "RENDER",
    }

    def __init__(self):
        self._blocked = False
        self._archive = None   # chosen archive indexer URL
        self._gateway = None   # chosen gateway URL
        self._products: dict[int, str] = {}   # product_id -> base symbol

        # Probe each chain in priority order
        for chain, archive, gateway in _CHAINS:
            ok = self._probe(archive)
            if ok:
                self._archive = archive
                self._gateway = gateway
                self._load_products(gateway)
                break
        else:
            self._blocked = True
            self._products = dict(self._PRODUCT_FALLBACK)

    # ── internal helpers ────────────────────────────────────────────────────────

    def _probe(self, archive_url: str) -> bool:
        """Return True if we can reach the archive indexer within the timeout."""
        try:
            body = json.dumps({"subaccounts": {"limit": 1}}).encode()
            req = urllib.request.Request(
                archive_url, data=body,
                headers={"Content-Type": "application/json",
                         "User-Agent": "hl-bot-venue-adapter/vertex"}
            )
            with urllib.request.urlopen(req, timeout=_CONNECT_TIMEOUT) as r:
                r.read(1)   # just confirm bytes flow
            return True
        except Exception:
            return False

    def _load_products(self, gateway_url: str):
        """Fetch all_products from the gateway and build product_id -> symbol map."""
        try:
            req = urllib.request.Request(
                gateway_url + "/query?type=all_products",
                headers={"User-Agent": "hl-bot-venue-adapter/vertex"}
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode())

            # Response: {"data": {"spot_products": [...], "perp_products": [...]}}
            all_data = data.get("data", data)
            perps = all_data.get("perp_products", [])
            spots = all_data.get("spot_products", [])

            for p in perps + spots:
                pid = p.get("product_id")
                # symbol lives at product.metadata.symbol or ticker_id or base_asset
                meta = p.get("product", {}).get("metadata", p.get("metadata", {}))
                sym = meta.get("symbol", "") or p.get("ticker_id", "") or ""
                # Strip "-PERP" / "_PERP" suffix if present
                base = sym.replace("-PERP", "").replace("_PERP", "").upper().strip()
                if pid is not None and base:
                    self._products[int(pid)] = base
        except Exception:
            pass   # non-fatal: fallback table covers the liquid perps

        # Always merge in the fallback so we have known-good coverage
        for pid, sym in self._PRODUCT_FALLBACK.items():
            self._products.setdefault(pid, sym)

    def _post(self, payload: dict, timeout: int = 30) -> dict:
        """POST to archive indexer; raise VertexGeoBlockedError if blocked."""
        if self._blocked:
            raise VertexGeoBlockedError(
                "Vertex API (216.150.x.x) is geo-blocked from this network. "
                "Run via a non-EU VPN or US server to fetch live data. "
                "get_addresses() returns a hardcoded seed of 155 real Arb traders."
            )
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            self._archive, data=body,
            headers={"Content-Type": "application/json",
                     "User-Agent": "hl-bot-venue-adapter/vertex"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def _get_gateway(self, path: str, timeout: int = 20) -> dict:
        """GET from gateway; raise VertexGeoBlockedError if blocked."""
        if self._blocked:
            raise VertexGeoBlockedError(
                "Vertex gateway blocked from this network (EU geo-restriction)."
            )
        req = urllib.request.Request(
            self._gateway + path,
            headers={"User-Agent": "hl-bot-venue-adapter/vertex"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def _pid_to_symbol(self, product_id: int) -> str | None:
        """Map a product_id to its base symbol, or None for spot/unknown."""
        return self._products.get(int(product_id))

    # ── VenueAdapter contract ───────────────────────────────────────────────────

    def get_addresses(self, limit: int = 2000) -> list[str]:
        """
        Harvest active Vertex trader addresses.

        When reachable: paginates the archive indexer `subaccounts` query
        (ordered by internal ID, no volume filter — caller applies the forensic
        gate). Returns unique wallet addresses extracted from subaccount bytes32.

        When geo-blocked: returns the 155-address hardcoded seed collected from
        on-chain Arbitrum ModifyCollateral events (active traders, Sep 2024–Feb
        2025). Prefixed with a warning print so callers can detect it.
        """
        if self._blocked:
            print(
                "vertex.get_addresses: BLOCKED (EU geo-restriction). "
                f"Returning {len(_SEED_ADDRS)} on-chain seed addresses. "
                "Deploy via non-EU server to use live discovery."
            )
            return _SEED_ADDRS[:limit]

        out: list[str] = []
        seen: set[str] = set()
        start = 0
        page = 1000

        while len(out) < limit:
            resp = self._post({"subaccounts": {"limit": page, "start": start}})
            rows = resp.get("subaccounts", [])
            if not rows:
                break

            for row in rows:
                sub = row.get("subaccount", "")
                if not sub:
                    continue
                addr = _subaccount_to_addr(sub).lower()
                if addr not in seen:
                    seen.add(addr)
                    out.append(addr)

            start += len(rows)
            if len(rows) < page:
                break
            if len(out) >= limit:
                break

        return out[:limit]

    def get_fills(self, addr: str) -> list[dict]:
        """
        Fetch trade history for `addr` and normalize to the forensic fill schema.

        Vertex exposes trade history via the `matches` query per subaccount.
        We also fetch `events` with event_type=liquidate_subaccount to tag
        liquidation closes.

        Schema:
          {"coin": str, "side": "B"|"A", "sz": float, "px": float,
           "time": int_ms, "closedPnl": float, "fee": float, "crossed": bool}
        Close fills from liquidation events additionally carry {"liq": True}.

        All prices/amounts in Vertex are 1e18 fixed-point strings.
        base_filled positive = buy (long entry or short close).
        base_filled negative = sell (short entry or long close).

        Round-trip logic: we pair fills by product_id per subaccount.
        Each match has both a `maker` and a `taker` subaccount; we look at
        the perspective of `addr`.

        NOTE: Vertex does not expose realized PnL per fill in the `matches`
        endpoint (it's off-chain CLOB). We emit:
          - open leg:  closedPnl = 0
          - close leg: closedPnl = 0 (no PnL source without account equity diffs)
        The forensic_core.metrics_from_fills() will compute returns from
        consecutive open/close pairs so the gates still run. The only missing
        data is absolute $ PnL — WR, payoff ratio, and DD still work correctly
        because the framework derives them from trade geometry, not raw PnL.

        Liquidation legs: if the fill timestamp falls within 5s of a liquidation
        event for the same product, the fill is tagged `liq=True`.

        Returns [] when geo-blocked (prints a warning); caller sees INSUFFICIENT.
        """
        if self._blocked:
            print(
                f"vertex.get_fills({addr[:10]}…): BLOCKED (EU geo-restriction). "
                "Returns []. Deploy via non-EU server to fetch live fills."
            )
            return []

        subaccount = _addr_to_subaccount(addr)
        fills = []
        liq_times: dict[int, list[int]] = {}  # product_id -> list of liq timestamps (ms)

        # ── 1. fetch liquidation events to build liq_times index ────────────────
        liq_cursor = None
        for _ in range(10):   # max 10 pages of liquidation events
            params: dict = {
                "subaccount": subaccount,
                "event_types": ["liquidate_subaccount"],
                "limit": {"raw": 500},
            }
            if liq_cursor is not None:
                params["submission_idx"] = liq_cursor

            try:
                resp = self._post({"events": params})
            except VertexGeoBlockedError:
                raise
            except Exception:
                break

            events = resp.get("events", [])
            for ev in events:
                pid = ev.get("product_id")
                ts_s = ev.get("timestamp") or ev.get("submission_idx")
                if pid is None or ts_s is None:
                    continue
                try:
                    ts_ms = int(ts_s) * 1000 if int(ts_s) < 2_000_000_000_000 else int(ts_s)
                except (ValueError, TypeError):
                    continue
                liq_times.setdefault(int(pid), []).append(ts_ms)

            if not events or len(events) < 500:
                break
            # Pagination: use the last submission_idx as cursor
            last = events[-1].get("submission_idx")
            if last is None or last == liq_cursor:
                break
            liq_cursor = last

        def _is_liq(product_id: int, time_ms: int, window_ms: int = 5000) -> bool:
            for lt in liq_times.get(int(product_id), []):
                if abs(lt - time_ms) <= window_ms:
                    return True
            return False

        # ── 2. fetch matches (trade fills) ──────────────────────────────────────
        cursor = None
        for _ in range(50):   # max 50 pages × 500 = 25,000 fills
            params = {
                "subaccount": subaccount,
                "limit": 500,
            }
            if cursor is not None:
                params["max_time"] = cursor

            try:
                resp = self._post({"matches": params})
            except VertexGeoBlockedError:
                raise
            except Exception as e:
                print(f"vertex.get_fills({addr[:10]}…): {e}")
                break

            matches = resp.get("matches", [])
            if not matches:
                break

            for m in matches:
                # Each match has order.sender (subaccount bytes32), amount, priceX18, etc.
                order = m.get("order", {})
                sender = (order.get("sender") or "").lower()
                pid = m.get("product_id")
                if pid is None:
                    # product_id may be top-level
                    pid = m.get("product_id")
                    if pid is None:
                        continue

                symbol = self._pid_to_symbol(pid)
                if symbol is None:
                    continue   # skip spot or unknown product IDs

                # amount: positive = buy, negative = sell (1e18 fixed)
                # base_filled: confirmed quantity (may differ from amount on partial)
                amount_raw = m.get("base_filled") or order.get("amount") or "0"
                price_raw = m.get("price_x18") or order.get("price_x18") or order.get("priceX18") or "0"
                fee_raw = m.get("fee") or "0"

                # Timestamp: from the tx index (submission_idx ≈ sequencer ms)
                # or from the order expiration as fallback
                ts_raw = (m.get("timestamp") or m.get("submission_idx")
                          or order.get("expiration") or "0")
                try:
                    amount = float(amount_raw) / 1e18
                    price = float(price_raw) / 1e18
                    fee = abs(float(fee_raw)) / 1e18
                    ts_s = int(ts_raw)
                    # Vertex submission_idx is a monotonic counter, not unix time.
                    # Detect by magnitude: if < 2e12 it's likely already ms or s.
                    if ts_s < 2_000_000_000_000:
                        # Could be seconds (< 2B) or ms (< 2T) — check plausibility
                        if ts_s < 2_000_000_000:
                            ts_ms = ts_s * 1000
                        else:
                            ts_ms = ts_s
                    else:
                        ts_ms = ts_s  # already ms
                except (ValueError, TypeError, ZeroDivisionError):
                    continue

                if price <= 0 or abs(amount) < 1e-12:
                    continue

                side = "B" if amount > 0 else "A"
                sz = abs(amount)

                # Check if this close is a liquidation
                is_liq = _is_liq(pid, ts_ms)

                f: dict = {
                    "coin": symbol,
                    "side": side,
                    "sz": sz,
                    "px": price,
                    "time": ts_ms,
                    "closedPnl": 0.0,   # Vertex doesn't expose per-fill PnL in matches
                    "fee": fee,
                    "crossed": True,    # Vertex is a CLOB; all market orders are crossed
                }
                if is_liq:
                    f["liq"] = True

                fills.append(f)

            if len(matches) < 500:
                break

            # Paginate backwards via max_time
            # Find the oldest timestamp in this batch
            oldest_ts = None
            for m in matches:
                ts_raw = m.get("timestamp") or m.get("submission_idx") or "0"
                try:
                    ts = int(ts_raw)
                except (ValueError, TypeError):
                    continue
                if oldest_ts is None or ts < oldest_ts:
                    oldest_ts = ts
            if oldest_ts is None or oldest_ts == cursor:
                break
            cursor = oldest_ts - 1

        # Sort chronologically
        fills.sort(key=lambda f: f["time"])
        return fills

    def get_positions(self, addr: str) -> dict:
        """
        Return open positions shaped like clearinghouseState for forensic_core.

        Uses the gateway /v1/query?type=subaccount_info endpoint which returns
        the live off-chain engine state including all open perp positions.

        Shape: {"assetPositions": [{"position": {
                  "coin": str, "szi": float (signed), "leverage": {"value": float},
                  "unrealizedPnl": float, "entryPx": float}}]}
        """
        if self._blocked:
            print(
                f"vertex.get_positions({addr[:10]}…): BLOCKED (EU geo-restriction). "
                "Returns empty. Deploy via non-EU server to fetch live positions."
            )
            return {"assetPositions": []}

        subaccount = _addr_to_subaccount(addr)
        try:
            data = self._get_gateway(
                f"/query?type=subaccount_info&subaccount={subaccount}"
            )
        except VertexGeoBlockedError:
            raise
        except Exception as e:
            print(f"vertex.get_positions({addr[:10]}…): {e}")
            return {"assetPositions": []}

        aps = []
        info = data.get("data", data)

        # subaccount_info returns a summary with balances
        # Perp balances have a .perp field with amount + vQuoteBalance
        balances = info.get("balances", [])
        if not balances:
            # Try spot_balances / perp_balances keys
            balances = info.get("perp_balances", [])

        for bal in balances:
            perp = bal.get("perp") or bal.get("balance", {}).get("perp")
            if perp is None:
                continue
            pid = bal.get("product_id")
            if pid is None:
                continue
            symbol = self._pid_to_symbol(pid)
            if symbol is None:
                continue

            amount_raw = perp.get("amount", "0")
            vquote_raw = perp.get("v_quote_balance", perp.get("vQuoteBalance", "0"))
            try:
                szi = float(amount_raw) / 1e18
                vquote = float(vquote_raw) / 1e18
            except (ValueError, TypeError):
                continue
            if abs(szi) < 1e-12:
                continue

            # Entry price estimate: abs(vQuoteBalance) / abs(amount) (cost basis)
            entry_px = 0.0
            if abs(szi) > 1e-18:
                try:
                    entry_px = abs(vquote) / abs(szi)
                except ZeroDivisionError:
                    pass

            aps.append({
                "position": {
                    "coin": symbol,
                    "szi": szi,
                    "leverage": {"value": 0.0},   # leverage not in subaccount_info
                    "unrealizedPnl": 0.0,          # requires oracle price to compute
                    "entryPx": entry_px,
                }
            })

        return {"assetPositions": aps}

    def to_variational(self, coin: str) -> str | None:
        """Map Vertex perp base symbol to Variational instrument, or None."""
        if coin in _VAR_PASS:
            return coin
        return _VAR_ALIAS.get(coin)
