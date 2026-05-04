import io
import json
import os
import re
import asyncio
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import discord
import qrcode
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv


BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_STORE_DESCRIPTION = "Clique em Comprar, escolha o produto e confirme o pedido antes de gerar o Pix."
PIX_CITY = "SAO PAULO"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_dt() -> datetime:
    return datetime.now(timezone.utc)


def br_datetime() -> str:
    return datetime.now().strftime("%d/%m/%Y as %H:%M")


def money(value: float) -> str:
    return f"R$ {value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def parse_money(value: str) -> float:
    cleaned = value.strip().replace("R$", "").replace(" ", "")
    if "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")
    return round(float(cleaned), 2)


# ──────────────────────────────────────────────
# DATABASE: um arquivo JSON por servidor
# ──────────────────────────────────────────────

def db_path(guild_id: int) -> Path:
    """Retorna o caminho do banco de dados para um servidor específico."""
    return DATA_DIR / f"guild_{guild_id}.json"


def _empty_db() -> dict[str, Any]:
    return {
        "products": {},
        "coupons": {},
        "users": {},
        "orders": [],
        "pending_orders": [],
        "ratings": [],
        "pix": {},
        "settings": {},
        "carts": {},
        "cart_coupons": {},
        "tickets": {},
        "counters": {"product": 0, "order": 0, "ticket": 0},
    }


def load_db(guild_id: int) -> dict[str, Any]:
    DATA_DIR.mkdir(exist_ok=True)
    path = db_path(guild_id)
    if not path.exists():
        db = _empty_db()
        save_db(guild_id, db)
        return db

    with path.open("r", encoding="utf-8") as file:
        db = json.load(file)

    db.setdefault("products", {})
    db.setdefault("coupons", {})
    db.setdefault("users", {})
    db.setdefault("orders", [])
    db.setdefault("pending_orders", [])
    db.setdefault("ratings", [])
    db.setdefault("pix", {})
    db.setdefault("settings", {})
    db.setdefault("carts", {})
    db.setdefault("cart_coupons", {})
    db.setdefault("tickets", {})
    db.setdefault("counters", {})
    db["counters"].setdefault("product", 0)
    db["counters"].setdefault("order", 0)
    db["counters"].setdefault("ticket", 0)
    return db


def save_db(guild_id: int, db: dict[str, Any]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    with db_path(guild_id).open("w", encoding="utf-8") as file:
        json.dump(db, file, indent=2, ensure_ascii=False)


def get_guild_id(interaction: discord.Interaction) -> int:
    """Retorna o ID do servidor da interaction. Levanta erro se não houver."""
    if interaction.guild_id is None:
        raise ValueError("Este comando só pode ser usado dentro de um servidor.")
    return interaction.guild_id


# ──────────────────────────────────────────────
# HELPERS
# ──────────────────────────────────────────────

def next_product_id(db: dict[str, Any]) -> str:
    db["counters"]["product"] = int(db["counters"].get("product", 0)) + 1
    return f"PROD{db['counters']['product']:04d}"


def next_order_number(db: dict[str, Any]) -> int:
    db["counters"]["order"] = int(db["counters"].get("order", 0)) + 1
    return int(db["counters"]["order"])


def next_ticket_number(db: dict[str, Any]) -> int:
    db["counters"]["ticket"] = int(db["counters"].get("ticket", 0)) + 1
    return int(db["counters"]["ticket"])


def get_user(db: dict[str, Any], user_id: int) -> dict[str, Any]:
    key = str(user_id)
    db["users"].setdefault(key, {"history": []})
    return db["users"][key]


def get_cart(db: dict[str, Any], user_id: int) -> list[dict[str, Any]]:
    key = str(user_id)
    db["carts"].setdefault(key, [])
    return db["carts"][key]


def clear_cart(db: dict[str, Any], user_id: int) -> None:
    db["carts"][str(user_id)] = []


def is_admin(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator


async def admin_only(interaction: discord.Interaction) -> bool:
    if is_admin(interaction):
        return True
    await interaction.response.send_message("🚫 Apenas administradores podem usar este comando.", ephemeral=True)
    return False


def active_products(db: dict[str, Any]) -> dict[str, Any]:
    return {pid: p for pid, p in db["products"].items() if int(p.get("stock", 0)) > 0 and p.get("active", True)}


def store_counts(db: dict[str, Any]) -> tuple[int, int]:
    products = active_products(db)
    stock = sum(int(product.get("stock", 0)) for product in products.values())
    return len(products), stock


def valid_png_url(url: str) -> bool:
    value = url.strip()
    return not value or value.lower().startswith(("http://", "https://")) and value.lower().endswith(".png")


def safe_channel_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    normalized = re.sub(r"[^a-zA-Z0-9-]+", "-", normalized.lower())
    return normalized.strip("-")[:80] or "pedido"


def parse_duration(value: str) -> int:
    text = value.strip().lower()
    if text in {"0", "ilimitado", "sem", "nunca"}:
        return 0
    match = re.fullmatch(r"(\d+)([smhd])", text)
    if not match:
        raise ValueError("Use duracao como 900s, 90m, 2h, 7d ou 0.")
    amount = int(match.group(1))
    unit = match.group(2)
    multipliers = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return amount * multipliers[unit]


def coupon_expired(coupon: dict[str, Any]) -> bool:
    expires_at = coupon.get("expires_at")
    if not expires_at:
        return False
    return now_dt() > datetime.fromisoformat(expires_at)


def apply_coupon(db: dict[str, Any], code: str, subtotal: float) -> tuple[float, dict[str, Any]]:
    coupon = db["coupons"].get(code.strip().upper())
    if not coupon:
        raise ValueError("Cupom inválido.")
    if coupon_expired(coupon):
        raise ValueError("Cupom expirado.")
    uses_left = int(coupon.get("uses_left", 0))
    if uses_left < 0:
        raise ValueError("Cupom esgotado.")

    value = float(coupon["value"])
    if coupon["type"] == "porcentagem":
        discount = subtotal * (value / 100)
    else:
        discount = value
    discount = min(subtotal, round(discount, 2))
    total = max(0, round(subtotal - discount, 2))
    return total, {"code": coupon["code"], "type": coupon["type"], "value": value, "discount": discount}


def clean_pix_text(value: str, limit: int) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = "".join(char for char in value.upper() if char.isalnum() or char in " .-")
    return (value or "LOJA")[:limit]


def tlv(field: str, value: str) -> str:
    return f"{field}{len(value):02d}{value}"


def crc16(payload: str) -> str:
    crc = 0xFFFF
    for byte in payload.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def pix_payload(key: str, name: str, amount: float, txid: str) -> str:
    merchant = tlv("00", "br.gov.bcb.pix") + tlv("01", key.strip())
    payload = (
        tlv("00", "01")
        + tlv("26", merchant)
        + tlv("52", "0000")
        + tlv("53", "986")
        + tlv("54", f"{amount:.2f}")
        + tlv("58", "BR")
        + tlv("59", clean_pix_text(name, 25))
        + tlv("60", clean_pix_text(PIX_CITY, 15))
        + tlv("62", tlv("05", clean_pix_text(txid, 25)))
    )
    partial = payload + "6304"
    return partial + crc16(partial)


def qr_file(payload: str) -> discord.File:
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(payload)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    buffer.seek(0)
    return discord.File(buffer, filename="pix-qrcode.png")


def find_order(db: dict[str, Any], order_id: str) -> dict[str, Any] | None:
    return next((order for order in db["pending_orders"] if order["id"].upper() == order_id.upper()), None)


def user_has_pending_order(db: dict[str, Any], user_id: int) -> dict[str, Any] | None:
    return next(
        (
            order
            for order in db["pending_orders"]
            if int(order["buyer_id"]) == user_id and order["status"] in {"created", "pix_generated"}
        ),
        None,
    )


def cart_totals(db: dict[str, Any], cart: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
    items = []
    subtotal = 0.0
    for entry in cart:
        product = db["products"].get(entry["product_id"])
        if not product:
            continue
        quantity = int(entry.get("quantity", 1))
        price = float(product["price"])
        line_total = round(price * quantity, 2)
        subtotal += line_total
        items.append(
            {
                "product_id": entry["product_id"],
                "name": product["name"],
                "price": price,
                "quantity": quantity,
                "line_total": line_total,
                "image": product.get("image", ""),
            }
        )
    return items, round(subtotal, 2)


def build_store_embed(db: dict[str, Any]) -> discord.Embed:
    settings = db["settings"]
    products_count, total_stock = store_counts(db)
    title = settings.get("store_title") or "🛒 Loja Digital"
    description = settings.get("store_description") or DEFAULT_STORE_DESCRIPTION
    embed = discord.Embed(title=title, description=description, color=discord.Color.green())
    embed.add_field(name="Catálogo", value=f"{products_count} produtos ativos", inline=True)
    embed.add_field(name="Estoque", value=f"{total_stock} unidades disponíveis", inline=True)
    image = settings.get("store_image")
    if image:
        embed.set_image(url=image)
    embed.set_footer(text="Pagamento via Pix com aprovação manual")
    return embed


async def update_store_message(guild: discord.Guild | None = None) -> None:
    if guild is None:
        return
    db = load_db(guild.id)
    settings = db["settings"]
    channel_id = settings.get("store_channel_id")
    message_id = settings.get("store_message_id")
    if not channel_id or not message_id:
        return

    channel = guild.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except discord.HTTPException:
            return
    if not isinstance(channel, discord.TextChannel):
        return

    try:
        message = await channel.fetch_message(int(message_id))
        await message.edit(embed=build_store_embed(db), view=StoreView())
    except discord.HTTPException:
        return


async def send_log(guild: discord.Guild | None, embed: discord.Embed) -> None:
    if guild is None:
        return
    db = load_db(guild.id)
    channel_id = db["settings"].get("logs_channel_id")
    if not channel_id:
        return
    channel = guild.get_channel(int(channel_id))
    if isinstance(channel, discord.TextChannel):
        await channel.send(embed=embed)


async def delete_channel_countdown(channel: discord.TextChannel, reason: str) -> None:
    try:
        message = await channel.send(f"🗑️ {reason}\nEste canal será excluído em **30 segundos**.")
        for seconds in (20, 10, 5):
            await asyncio.sleep(30 - seconds if seconds == 20 else 10 if seconds == 10 else 5)
            await message.edit(content=f"🗑️ {reason}\nExcluindo em **{seconds} segundos**.")
        await asyncio.sleep(5)
        await channel.delete(reason=reason)
    except discord.HTTPException:
        return


def get_staff_overwrites(guild: discord.Guild, kind: str) -> dict[Any, discord.PermissionOverwrite]:
    db = load_db(guild.id)
    overwrites: dict[Any, discord.PermissionOverwrite] = {}
    role_key = "sales_role_id" if kind == "sales" else "ticket_role_id"
    role_id = db["settings"].get(role_key)
    if role_id:
        role = guild.get_role(int(role_id))
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    for role in guild.roles:
        if role.permissions.administrator:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    return overwrites


def disable_all(view: discord.ui.View) -> discord.ui.View:
    for child in view.children:
        if isinstance(child, (discord.ui.Button, discord.ui.Select)):
            child.disabled = True
    return view


async def create_order_channel(interaction: discord.Interaction, order: dict[str, Any]) -> discord.TextChannel | None:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return None
    db = load_db(interaction.guild_id)
    category_id = db["settings"].get("sales_category_id")
    category = interaction.guild.get_channel(int(category_id)) if category_id else None
    if category is not None and not isinstance(category, discord.CategoryChannel):
        category = None

    bot_member = interaction.guild.me
    if bot_member is None:
        return None

    overwrites = {
        interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    overwrites.update(get_staff_overwrites(interaction.guild, "sales"))

    try:
        channel = await interaction.guild.create_text_channel(
            name=safe_channel_name(f"pedido-{order['number']}"),
            category=category,
            overwrites=overwrites,
            reason="Canal de pedido criado pelo bot de vendas",
        )
        return channel
    except discord.HTTPException:
        return None


# ──────────────────────────────────────────────
# MODALS
# ──────────────────────────────────────────────

class ProductModal(discord.ui.Modal):
    def __init__(self, product_id: str | None = None, product: dict[str, Any] | None = None):
        self.product_id = product_id
        title = "Editar produto" if product_id else "Adicionar produto"
        super().__init__(title=title)
        product = product or {}
        self.name = discord.ui.TextInput(label="Nome do produto", max_length=100, default=product.get("name", ""))
        self.description = discord.ui.TextInput(
            label="Descrição",
            style=discord.TextStyle.paragraph,
            max_length=500,
            default=product.get("description", ""),
        )
        self.price = discord.ui.TextInput(label="Preço", placeholder="Ex: 12,30", max_length=20, default=str(product.get("price", "")))
        self.stock = discord.ui.TextInput(label="Estoque", placeholder="Ex: 10000", max_length=12, default=str(product.get("stock", "")))
        self.image = discord.ui.TextInput(
            label="Imagem .png",
            placeholder="Ex: https://imgur.com/LnGrJKd.png",
            required=False,
            max_length=300,
            default=product.get("image", ""),
        )
        self.add_item(self.name)
        self.add_item(self.description)
        self.add_item(self.price)
        self.add_item(self.stock)
        self.add_item(self.image)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("🚫 Apenas administradores podem salvar produtos.", ephemeral=True)
            return
        try:
            price = parse_money(str(self.price.value))
            stock = int(str(self.stock.value).strip())
        except ValueError:
            await interaction.response.send_message("🚫 Preço ou estoque inválido.", ephemeral=True)
            return
        image_url = str(self.image.value).strip()
        if not valid_png_url(image_url):
            await interaction.response.send_message("🚫 A imagem precisa ser um link terminado em .png.", ephemeral=True)
            return

        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        product_id = self.product_id or next_product_id(db)
        previous = db["products"].get(product_id, {})
        db["products"][product_id] = {
            "id": product_id,
            "name": str(self.name.value).strip(),
            "description": str(self.description.value).strip(),
            "price": round(price, 2),
            "stock": max(0, stock),
            "image": image_url,
            "delivery": previous.get("delivery", ""),
            "updated_at": now(),
        }
        save_db(guild_id, db)
        await update_store_message(interaction.guild)

        embed = discord.Embed(title="✅ Produto salvo", color=discord.Color.green())
        embed.add_field(name="ID", value=f"`{product_id}`", inline=True)
        embed.add_field(name="Nome", value=db["products"][product_id]["name"], inline=True)
        embed.add_field(name="Preço", value=money(price), inline=True)
        embed.add_field(name="Estoque", value=str(max(0, stock)), inline=True)
        if image_url:
            embed.set_thumbnail(url=image_url)
        await interaction.response.send_message(embed=embed, ephemeral=True)


class StoreModal(discord.ui.Modal, title="Postar loja"):
    store_title = discord.ui.TextInput(label="Título", placeholder="Ex: Loja Digital", max_length=100)
    description = discord.ui.TextInput(
        label="Descrição",
        style=discord.TextStyle.paragraph,
        default=DEFAULT_STORE_DESCRIPTION,
        max_length=500,
    )
    image = discord.ui.TextInput(
        label="Imagem/banner .png",
        placeholder="Opcional: https://imgur.com/LnGrJKd.png",
        required=False,
        max_length=300,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("🚫 Apenas administradores podem postar loja.", ephemeral=True)
            return
        image_url = str(self.image.value).strip()
        if not valid_png_url(image_url):
            await interaction.response.send_message("🚫 A imagem precisa terminar com .png.", ephemeral=True)
            return
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        db["settings"]["store_title"] = str(self.store_title.value).strip()
        db["settings"]["store_description"] = str(self.description.value).strip()
        db["settings"]["store_image"] = image_url
        save_db(guild_id, db)
        message = await interaction.channel.send(embed=build_store_embed(db), view=StoreView())
        db = load_db(guild_id)
        db["settings"]["store_channel_id"] = message.channel.id
        db["settings"]["store_message_id"] = message.id
        save_db(guild_id, db)
        await interaction.response.send_message("✅ Loja postada e pronta para atualizar automaticamente.", ephemeral=True)


class DeliveryModal(discord.ui.Modal):
    def __init__(self, product_id: str, product_name: str):
        super().__init__(title="Configurar entrega")
        self.product_id = product_id
        self.delivery = discord.ui.TextInput(
            label=f"Entrega de {product_name[:30]}",
            style=discord.TextStyle.paragraph,
            placeholder="Cole aqui a key, link ou instrução de entrega.",
            max_length=1500,
        )
        self.add_item(self.delivery)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("🚫 Apenas administradores podem configurar entrega.", ephemeral=True)
            return
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        product = db["products"].get(self.product_id)
        if not product:
            await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
            return
        product["delivery"] = str(self.delivery.value).strip()
        save_db(guild_id, db)
        await interaction.response.send_message(f"✅ Entrega configurada para **{product['name']}**.", ephemeral=True)


class CouponModal(discord.ui.Modal, title="Adicionar cupom"):
    code = discord.ui.TextInput(label="Código do cupom", placeholder="Ex: DESCONTO10", max_length=50)

    def __init__(self, source: str):
        super().__init__()
        self.source = source

    async def on_submit(self, interaction: discord.Interaction):
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        cart = get_cart(db, interaction.user.id)
        items, subtotal = cart_totals(db, cart)
        if not items:
            await interaction.response.send_message("🚫 Seu carrinho está vazio.", ephemeral=True)
            return
        try:
            total, coupon = apply_coupon(db, str(self.code.value), subtotal)
        except ValueError as error:
            await interaction.response.send_message(f"🚫 {error}", ephemeral=True)
            return
        db["carts"][str(interaction.user.id)] = cart
        db.setdefault("cart_coupons", {})[str(interaction.user.id)] = coupon
        save_db(guild_id, db)
        await interaction.response.send_message(
            f"✅ Cupom adicionado com sucesso.\nDesconto: **{money(coupon['discount'])}**\nTotal: **{money(total)}**",
            ephemeral=True,
        )


# ──────────────────────────────────────────────
# VIEWS
# ──────────────────────────────────────────────

class RatingView(discord.ui.View):
    def __init__(self, order_id: str, guild_id: int):
        super().__init__(timeout=86400)
        self.order_id = order_id
        self.guild_id = guild_id

    async def rate(self, interaction: discord.Interaction, stars: int):
        db = load_db(self.guild_id)
        if any(r["order_id"] == self.order_id and int(r["user_id"]) == interaction.user.id for r in db["ratings"]):
            await interaction.response.send_message("⭐ Você já avaliou este pedido.", ephemeral=True)
            return
        db["ratings"].append({"order_id": self.order_id, "user_id": interaction.user.id, "user": str(interaction.user), "stars": stars, "date": now()})
        save_db(self.guild_id, db)
        await interaction.response.send_message(f"Obrigado pela avaliação: **{stars}/5** ⭐", ephemeral=True)

    @discord.ui.button(label="1", emoji="⭐", style=discord.ButtonStyle.gray)
    async def one(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.rate(interaction, 1)

    @discord.ui.button(label="2", emoji="⭐", style=discord.ButtonStyle.gray)
    async def two(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.rate(interaction, 2)

    @discord.ui.button(label="3", emoji="⭐", style=discord.ButtonStyle.gray)
    async def three(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.rate(interaction, 3)

    @discord.ui.button(label="4", emoji="⭐", style=discord.ButtonStyle.gray)
    async def four(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.rate(interaction, 4)

    @discord.ui.button(label="5", emoji="⭐", style=discord.ButtonStyle.green)
    async def five(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.rate(interaction, 5)


class StoreView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Comprar", emoji="🛒", style=discord.ButtonStyle.green, custom_id="v4:buy")
    async def buy(self, interaction: discord.Interaction, _: discord.ui.Button):
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        if not active_products(db):
            await interaction.response.send_message("📦 Nenhum produto disponível no momento.", ephemeral=True)
            return
        await interaction.response.send_message("Escolha um produto para adicionar ao carrinho:", view=ProductSelectView(guild_id), ephemeral=True)


class ProductSelectView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        db = load_db(guild_id)
        products = active_products(db)
        options = []
        for product_id, product in list(products.items())[:25]:
            options.append(
                discord.SelectOption(
                    label=product["name"][:100],
                    value=product_id,
                    description=f"{money(float(product['price']))} | Estoque: {int(product.get('stock', 0))}",
                    emoji="🛍️",
                )
            )
        self.add_item(ProductSelect(options, guild_id))


class ProductSelect(discord.ui.Select):
    def __init__(self, options: list[discord.SelectOption], guild_id: int):
        super().__init__(placeholder="Selecione o produto", min_values=1, max_values=1, options=options)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        db = load_db(self.guild_id)
        product_id = self.values[0]
        product = db["products"].get(product_id)
        if not product:
            await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
            return
        if int(product.get("stock", 0)) <= 0:
            await interaction.response.send_message("📦 Produto sem estoque.", ephemeral=True)
            return

        cart = get_cart(db, interaction.user.id)
        existing = next((item for item in cart if item["product_id"] == product_id), None)
        if existing:
            existing["quantity"] = int(existing.get("quantity", 1)) + 1
        else:
            cart.append({"product_id": product_id, "quantity": 1})
        save_db(self.guild_id, db)
        await interaction.response.send_message(embed=cart_embed(interaction.user, db), view=CartView(self.guild_id), ephemeral=True)


def cart_embed(user: discord.abc.User, db: dict[str, Any]) -> discord.Embed:
    cart = get_cart(db, user.id)
    items, subtotal = cart_totals(db, cart)
    coupon = db.get("cart_coupons", {}).get(str(user.id))
    total = subtotal
    if coupon:
        try:
            total, coupon = apply_coupon(db, coupon["code"], subtotal)
        except ValueError:
            coupon = None
            total = subtotal

    embed = discord.Embed(title=f"🛒 Carrinho de {user.display_name}", color=discord.Color.blurple())
    if not items:
        embed.description = "Seu carrinho está vazio."
        return embed
    for item in items:
        embed.add_field(
            name=f"{item['quantity']}x {item['name']}",
            value=f"{money(item['price'])} cada • {money(item['line_total'])}",
            inline=False,
        )
    embed.add_field(name="Subtotal", value=money(subtotal), inline=True)
    if coupon:
        embed.add_field(name="Cupom", value=f"{coupon['code']} (-{money(coupon['discount'])})", inline=True)
    embed.add_field(name="Total", value=money(total), inline=True)
    first_image = next((item["image"] for item in items if item.get("image")), "")
    if first_image:
        embed.set_thumbnail(url=first_image)
    return embed


class CartView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=300)
        self.guild_id = guild_id

    @discord.ui.button(label="Quantidade", emoji="🔢", style=discord.ButtonStyle.gray, row=0)
    async def quantity(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        cart = get_cart(db, interaction.user.id)
        if not cart:
            await interaction.response.send_message("🚫 Seu carrinho está vazio.", ephemeral=True)
            return
        if len(cart) == 1:
            await interaction.response.send_message("Altere a quantidade:", view=QuantityButtons(cart[0]["product_id"], self.guild_id), ephemeral=True)
            return
        await interaction.response.send_message("Escolha qual produto alterar:", view=QuantitySelectView(interaction.user.id, self.guild_id), ephemeral=True)

    @discord.ui.button(label="Finalizar compra", emoji="✅", style=discord.ButtonStyle.green, row=1)
    async def finish(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        if user_has_pending_order(db, interaction.user.id):
            await interaction.response.send_message("⚠️ Você já tem um pedido pendente. Pague ou cancele antes de criar outro.", ephemeral=True)
            return
        cart = get_cart(db, interaction.user.id)
        items, subtotal = cart_totals(db, cart)
        if not items:
            await interaction.response.send_message("🚫 Seu carrinho está vazio.", ephemeral=True)
            return
        for item in items:
            product = db["products"].get(item["product_id"])
            if not product or int(product.get("stock", 0)) < int(item["quantity"]):
                await interaction.response.send_message(f"📦 Estoque insuficiente para **{item['name']}**.", ephemeral=True)
                return
        await interaction.response.edit_message(embed=confirm_embed(interaction.user, db), view=ConfirmCartView(self.guild_id))

    @discord.ui.button(label="Adicionar produto", emoji="➕", style=discord.ButtonStyle.blurple, row=1)
    async def more(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        if not active_products(db):
            await interaction.response.send_message("📦 Nenhum produto disponível.", ephemeral=True)
            return
        await interaction.response.send_message("Escolha mais um produto:", view=ProductSelectView(self.guild_id), ephemeral=True)

    @discord.ui.button(label="Cancelar", emoji="❌", style=discord.ButtonStyle.red, row=1)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        clear_cart(db, interaction.user.id)
        db.get("cart_coupons", {}).pop(str(interaction.user.id), None)
        save_db(self.guild_id, db)
        await interaction.response.edit_message(content="❌ Carrinho cancelado.", embed=None, view=None)


class QuantitySelectView(discord.ui.View):
    def __init__(self, user_id: int, guild_id: int):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        db = load_db(guild_id)
        cart = get_cart(db, user_id)
        options = []
        for item in cart[:25]:
            product = db["products"].get(item["product_id"])
            if product:
                options.append(
                    discord.SelectOption(
                        label=product["name"][:100],
                        value=item["product_id"],
                        description=f"Quantidade atual: {int(item.get('quantity', 1))}",
                        emoji="📦",
                    )
                )
        self.add_item(QuantitySelect(options, guild_id))


class QuantitySelect(discord.ui.Select):
    def __init__(self, options: list[discord.SelectOption], guild_id: int):
        super().__init__(placeholder="Produto para alterar quantidade", options=options)
        self.guild_id = guild_id

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message("Altere a quantidade:", view=QuantityButtons(self.values[0], self.guild_id), ephemeral=True)


class QuantityButtons(discord.ui.View):
    def __init__(self, product_id: str, guild_id: int):
        super().__init__(timeout=120)
        self.product_id = product_id
        self.guild_id = guild_id

    async def change(self, interaction: discord.Interaction, delta: int):
        db = load_db(self.guild_id)
        cart = get_cart(db, interaction.user.id)
        item = next((entry for entry in cart if entry["product_id"] == self.product_id), None)
        if not item:
            await interaction.response.send_message("🚫 Produto não está no carrinho.", ephemeral=True)
            return
        product = db["products"].get(self.product_id)
        if not product:
            await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
            return
        quantity = int(item.get("quantity", 1)) + delta
        if quantity > 10:
            await interaction.response.send_message("⚠️ Limite máximo de 10 unidades desse produto no carrinho.", ephemeral=True)
            return
        if quantity <= 0:
            cart.remove(item)
        else:
            item["quantity"] = quantity
        save_db(self.guild_id, db)
        await interaction.response.send_message(embed=cart_embed(interaction.user, db), view=CartView(self.guild_id), ephemeral=True)

    @discord.ui.button(label="+1 unidade", emoji="➕", style=discord.ButtonStyle.green)
    async def plus(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.change(interaction, 1)

    @discord.ui.button(label="-1 unidade", emoji="➖", style=discord.ButtonStyle.red)
    async def minus(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.change(interaction, -1)


def confirm_embed(user: discord.abc.User, db: dict[str, Any]) -> discord.Embed:
    embed = cart_embed(user, db)
    embed.title = "📦 Confirmar pedido"
    embed.description = "Confira tudo antes de criar o pedido."
    embed.set_footer(text="Você pode adicionar cupom, confirmar ou cancelar.")
    return embed


class ConfirmCartView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=300)
        self.guild_id = guild_id

    @discord.ui.button(label="Confirmar pedido", emoji="✅", style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        existing = user_has_pending_order(db, interaction.user.id)
        if existing:
            await interaction.response.send_message(f"⚠️ Você já tem o pedido `{existing['id']}` pendente.", ephemeral=True)
            return

        cart = get_cart(db, interaction.user.id)
        items, subtotal = cart_totals(db, cart)
        if not items:
            await interaction.response.send_message("🚫 Seu carrinho está vazio.", ephemeral=True)
            return
        for item in items:
            product = db["products"].get(item["product_id"])
            if not product or int(product.get("stock", 0)) < int(item["quantity"]):
                await interaction.response.send_message(f"📦 Estoque insuficiente para **{item['name']}**.", ephemeral=True)
                return
            if not product.get("delivery"):
                await interaction.response.send_message(f"⚠️ O produto **{item['name']}** ainda não tem entrega configurada.", ephemeral=True)
                return

        coupon = db.get("cart_coupons", {}).get(str(interaction.user.id))
        total = subtotal
        coupon_data = None
        if coupon:
            try:
                total, coupon_data = apply_coupon(db, coupon["code"], subtotal)
            except ValueError:
                total = subtotal

        order_number = next_order_number(db)
        order_id = f"PIX{order_number:05d}"
        order = {
            "id": order_id,
            "number": order_number,
            "buyer_id": interaction.user.id,
            "buyer": str(interaction.user),
            "items": items,
            "subtotal": subtotal,
            "total": total,
            "coupon": coupon_data,
            "status": "created",
            "date": now(),
            "guild_id": self.guild_id,
        }
        db["pending_orders"].append(order)
        clear_cart(db, interaction.user.id)
        db.get("cart_coupons", {}).pop(str(interaction.user.id), None)
        save_db(self.guild_id, db)

        channel = await create_order_channel(interaction, order)
        if channel:
            order["channel_id"] = channel.id
            db = load_db(self.guild_id)
            stored = find_order(db, order_id)
            if stored:
                stored["channel_id"] = channel.id
            save_db(self.guild_id, db)
            await channel.send(
                content=f"{interaction.user.mention}",
                embed=order_embed(order, "✅ Pedido criado", "Gere o Pix quando estiver pronto para pagar."),
                view=PaymentView(order_id, self.guild_id),
            )

        await interaction.response.edit_message(
            content=f"✅ Pedido `{order_id}` criado." + (f" Acesse {channel.mention}." if channel else ""),
            embed=None,
            view=None,
        )

    @discord.ui.button(label="Adicionar cupom", emoji="🎟️", style=discord.ButtonStyle.blurple)
    async def coupon(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.send_modal(CouponModal("confirm"))

    @discord.ui.button(label="Cancelar", emoji="❌", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        clear_cart(db, interaction.user.id)
        db.get("cart_coupons", {}).pop(str(interaction.user.id), None)
        save_db(self.guild_id, db)
        await interaction.response.edit_message(content="❌ Pedido cancelado.", embed=None, view=None)


def order_embed(order: dict[str, Any], title: str, description: str) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=discord.Color.green())
    embed.add_field(name="Pedido", value=f"`{order['id']}`", inline=True)
    embed.add_field(name="Total", value=money(float(order["total"])), inline=True)
    products = "\n".join(f"{item['quantity']}x {item['name']} - {money(item['line_total'])}" for item in order["items"])
    embed.add_field(name="Produtos", value=products[:1024], inline=False)
    if order.get("coupon"):
        embed.add_field(name="Cupom", value=f"{order['coupon']['code']} (-{money(order['coupon']['discount'])})", inline=True)
    embed.set_footer(text="Pagamento manual via Pix")
    image = next((item.get("image") for item in order["items"] if item.get("image")), "")
    if image:
        embed.set_thumbnail(url=image)
    return embed


class PaymentView(discord.ui.View):
    def __init__(self, order_id: str, guild_id: int):
        super().__init__(timeout=None)
        self.order_id = order_id
        self.guild_id = guild_id

    @discord.ui.button(label="Gerar Pix", emoji="💠", style=discord.ButtonStyle.blurple)
    async def pix(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        order = find_order(db, self.order_id)
        if not order:
            await interaction.response.send_message("🚫 Pedido não encontrado.", ephemeral=True)
            return
        if int(order["buyer_id"]) != interaction.user.id and not is_admin(interaction):
            await interaction.response.send_message("🚫 Este pedido não é seu.", ephemeral=True)
            return
        if order["status"] == "cancelled":
            await interaction.response.send_message("🚫 Este pedido foi cancelado.", ephemeral=True)
            return
        if order["status"] == "paid":
            await interaction.response.send_message("🚫 Este pedido já foi aprovado.", ephemeral=True)
            return
        pix = db["pix"]
        if not pix.get("key"):
            await interaction.response.send_message("🚫 Pix ainda não cadastrado pelo admin.", ephemeral=True)
            return

        payload = pix_payload(pix["key"], pix["name"], float(order["total"]), order["id"])
        order["status"] = "pix_generated"
        order["payload"] = payload
        order["pix_generated_at"] = now()
        save_db(self.guild_id, db)

        embed = order_embed(order, "💠 Pagamento Pix", "Pague usando o QR Code ou o Pix copia e cola.")
        embed.add_field(name="Pix copia e cola", value=f"```{payload}```", inline=False)
        embed.set_footer(text="Depois de pagar, envie o comprovante neste canal para o admin aprovar.")
        await send_log(interaction.guild, discord.Embed(title="💠 Pix gerado", description=f"Pedido `{order['id']}` - {money(float(order['total']))}", color=discord.Color.blurple()))
        await interaction.response.send_message(embed=embed, file=qr_file(payload))

    @discord.ui.button(label="Cancelar pedido", emoji="❌", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        order = find_order(db, self.order_id)
        if not order:
            await interaction.response.send_message("🚫 Pedido não encontrado.", ephemeral=True)
            return
        if int(order["buyer_id"]) != interaction.user.id and not is_admin(interaction):
            await interaction.response.send_message("🚫 Você não pode cancelar este pedido.", ephemeral=True)
            return
        if order["status"] == "paid":
            await interaction.response.send_message("🚫 Pedido já aprovado.", ephemeral=True)
            return
        order["status"] = "cancelled"
        order["cancelled_at"] = now()
        save_db(self.guild_id, db)
        await send_log(interaction.guild, discord.Embed(title="❌ Pedido cancelado", description=f"Pedido `{order['id']}`", color=discord.Color.red()))
        await interaction.response.edit_message(embed=order_embed(order, "❌ Pedido cancelado", "Este pedido foi cancelado."), view=None)


class DeliverySelect(discord.ui.Select):
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        db = load_db(guild_id)
        options = [
            discord.SelectOption(label=product["name"][:100], value=pid, description=f"ID: {pid}", emoji="📦")
            for pid, product in list(db["products"].items())[:25]
        ]
        super().__init__(placeholder="Escolha o produto", options=options)

    async def callback(self, interaction: discord.Interaction):
        db = load_db(self.guild_id)
        product = db["products"].get(self.values[0])
        if not product:
            await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
            return
        await interaction.response.send_modal(DeliveryModal(self.values[0], product["name"]))


class DeliverySelectView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=120)
        self.add_item(DeliverySelect(guild_id))


# ──────────────────────────────────────────────
# TICKETS
# ──────────────────────────────────────────────

class TicketPanelModal(discord.ui.Modal, title="Editar painel de ticket"):
    panel_title = discord.ui.TextInput(label="Título", placeholder="Ex: Central de Atendimento", max_length=100)
    description = discord.ui.TextInput(label="Descrição", style=discord.TextStyle.paragraph, placeholder="Explique quando abrir ticket.", max_length=500)
    image = discord.ui.TextInput(label="Imagem .png", placeholder="Opcional: https://imgur.com/LnGrJKd.png", required=False, max_length=300)
    options = discord.ui.TextInput(
        label="Opções do menu",
        style=discord.TextStyle.paragraph,
        placeholder="Suporte geral\nDúvidas\nPagamento",
        max_length=500,
    )
    footer = discord.ui.TextInput(label="Rodapé", placeholder="Opcional", required=False, max_length=100)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_admin(interaction):
            await interaction.response.send_message("🚫 Apenas administradores podem editar ticket.", ephemeral=True)
            return
        image_url = str(self.image.value).strip()
        if not valid_png_url(image_url):
            await interaction.response.send_message("🚫 A imagem precisa terminar com .png.", ephemeral=True)
            return
        options = [line.strip() for line in str(self.options.value).replace(",", "\n").splitlines() if line.strip()]
        if not options:
            await interaction.response.send_message("🚫 Coloque pelo menos uma opção de ticket.", ephemeral=True)
            return
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)
        db["settings"]["ticket_title"] = str(self.panel_title.value).strip()
        db["settings"]["ticket_description"] = str(self.description.value).strip()
        db["settings"]["ticket_image"] = image_url
        db["settings"]["ticket_options"] = options[:25]
        db["settings"]["ticket_footer"] = str(self.footer.value).strip()
        save_db(guild_id, db)
        await interaction.response.send_message("✅ Painel de ticket configurado.", ephemeral=True)


def ticket_embed(db: dict[str, Any]) -> discord.Embed:
    embed = discord.Embed(
        title=db["settings"].get("ticket_title") or "🎫 Central de Atendimento",
        description=db["settings"].get("ticket_description") or "Selecione abaixo o motivo do atendimento.",
        color=discord.Color.blurple(),
    )
    if db["settings"].get("ticket_image"):
        embed.set_image(url=db["settings"]["ticket_image"])
    if db["settings"].get("ticket_footer"):
        embed.set_footer(text=db["settings"]["ticket_footer"])
    return embed


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketReasonSelect())


class TicketReasonSelect(discord.ui.Select):
    def __init__(self):
        # Opções padrão; carregadas dinamicamente no callback por guild
        select_options = [discord.SelectOption(label="Suporte geral", value="Suporte geral", emoji="🎫")]
        super().__init__(placeholder="Selecione uma categoria de suporte", options=select_options, custom_id="v5:ticket_reason")

    async def callback(self, interaction: discord.Interaction):
        guild_id = get_guild_id(interaction)
        db = load_db(guild_id)

        # Recarrega opções do guild e valida seleção
        options = db["settings"].get("ticket_options") or ["Suporte geral", "Dúvidas", "Pagamento"]
        reason = self.values[0] if self.values[0] in options else options[0]

        for ticket in db["tickets"].values():
            if int(ticket["user_id"]) == interaction.user.id and ticket["status"] == "open":
                await interaction.response.send_message(f"⚠️ Você já tem um ticket aberto: <#{ticket['channel_id']}>.", ephemeral=True)
                return
        channel = await create_ticket_channel(interaction, reason, guild_id)
        if channel:
            await interaction.response.send_message(f"✅ Ticket criado: {channel.mention}", ephemeral=True)
        else:
            await interaction.response.send_message("🚫 Não consegui criar o ticket. Configure /categoriaticket e verifique permissões.", ephemeral=True)


async def create_ticket_channel(interaction: discord.Interaction, reason: str, guild_id: int) -> discord.TextChannel | None:
    if not interaction.guild or not isinstance(interaction.user, discord.Member):
        return None
    db = load_db(guild_id)
    category_id = db["settings"].get("ticket_category_id")
    category = interaction.guild.get_channel(int(category_id)) if category_id else None
    if category is not None and not isinstance(category, discord.CategoryChannel):
        category = None
    bot_member = interaction.guild.me
    if bot_member is None:
        return None
    ticket_number = next_ticket_number(db)
    overwrites = {
        interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    overwrites.update(get_staff_overwrites(interaction.guild, "ticket"))
    try:
        channel = await interaction.guild.create_text_channel(
            name=f"ticket-{ticket_number}",
            category=category,
            overwrites=overwrites,
            reason="Ticket criado pelo bot",
        )
    except discord.HTTPException:
        return None
    ticket_id = f"TICKET{ticket_number:05d}"
    db["tickets"][ticket_id] = {
        "id": ticket_id,
        "number": ticket_number,
        "channel_id": channel.id,
        "user_id": interaction.user.id,
        "user": str(interaction.user),
        "reason": reason,
        "status": "open",
        "created_at": now(),
        "last_activity": now(),
    }
    save_db(guild_id, db)
    embed = discord.Embed(title="🎫 Ticket aberto", description="Aguarde o atendimento da equipe.", color=discord.Color.blurple())
    embed.add_field(name="Motivo", value=reason, inline=True)
    embed.add_field(name="Cliente", value=interaction.user.mention, inline=True)
    await channel.send(content=interaction.user.mention, embed=embed, view=TicketChannelView(ticket_id, guild_id))
    await send_log(interaction.guild, discord.Embed(title="🎫 Ticket aberto", description=f"`{ticket_id}` - {reason}", color=discord.Color.blurple()))
    return channel


class TicketChannelView(discord.ui.View):
    def __init__(self, ticket_id: str, guild_id: int):
        super().__init__(timeout=None)
        self.ticket_id = ticket_id
        self.guild_id = guild_id

    @discord.ui.button(label="Fechar ticket", emoji="🔒", style=discord.ButtonStyle.red)
    async def close(self, interaction: discord.Interaction, _: discord.ui.Button):
        db = load_db(self.guild_id)
        ticket = db["tickets"].get(self.ticket_id)
        if not ticket:
            await interaction.response.send_message("🚫 Ticket não encontrado.", ephemeral=True)
            return
        ticket["status"] = "closed"
        ticket["closed_at"] = now()
        save_db(self.guild_id, db)
        await interaction.response.send_message("🔒 Ticket fechado. O canal será excluído em 30 segundos.")
        if isinstance(interaction.channel, discord.TextChannel):
            asyncio.create_task(delete_channel_countdown(interaction.channel, "Ticket fechado."))


# ──────────────────────────────────────────────
# BOT
# ──────────────────────────────────────────────

class SalesBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.add_view(StoreView())
        self.add_view(TicketPanelView())
        ticket_inactivity.start()
        await self.tree.sync()
        print("Comandos de barra sincronizados.")


load_dotenv()
bot = SalesBot()


@bot.event
async def on_ready():
    print(f"Bot online como {bot.user}")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    guild_id = message.guild.id
    db = load_db(guild_id)
    channel_id = str(message.channel.id)
    for ticket in db["tickets"].values():
        if str(ticket.get("channel_id")) == channel_id and ticket.get("status") == "open":
            ticket["last_activity"] = now()
            save_db(guild_id, db)
            break
    for order in db["pending_orders"]:
        if str(order.get("channel_id")) == channel_id and order.get("status") in {"created", "pix_generated"}:
            if message.attachments:
                await message.channel.send("✅ Comprovante recebido. Aguarde aprovação da equipe.")
                await send_log(message.guild, discord.Embed(title="📩 Comprovante recebido", description=f"Pedido `{order['id']}`", color=discord.Color.blurple()))
            break
    await bot.process_commands(message)


@tasks.loop(minutes=1)
async def ticket_inactivity():
    current = now_dt()
    DATA_DIR.mkdir(exist_ok=True)
    for db_file in DATA_DIR.glob("guild_*.json"):
        try:
            guild_id = int(db_file.stem.replace("guild_", ""))
        except ValueError:
            continue
        db = load_db(guild_id)
        changed = False
        for ticket in list(db["tickets"].values()):
            if ticket.get("status") != "open" or ticket.get("closing"):
                continue
            last = datetime.fromisoformat(ticket["last_activity"])
            if current - last >= timedelta(hours=1):
                ticket["closing"] = True
                changed = True
                channel = bot.get_channel(int(ticket["channel_id"]))
                if isinstance(channel, discord.TextChannel):
                    asyncio.create_task(delete_channel_countdown(channel, "Ticket inativo há 1 hora."))
                    ticket["status"] = "closed"
                    ticket["closed_at"] = now()
        if changed:
            save_db(guild_id, db)


@ticket_inactivity.before_loop
async def before_ticket_inactivity():
    await bot.wait_until_ready()


# ──────────────────────────────────────────────
# COMANDOS
# ──────────────────────────────────────────────

@bot.tree.command(name="add-produto", description="[ADMIN] Abre modal para adicionar produto")
async def add_produto(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    await interaction.response.send_modal(ProductModal())


@bot.tree.command(name="editar-produto", description="[ADMIN] Edita produto pelo ID")
async def editar_produto(interaction: discord.Interaction, id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    product = db["products"].get(id.upper())
    if not product:
        await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
        return
    await interaction.response.send_modal(ProductModal(id.upper(), product))


@bot.tree.command(name="ver-produtos", description="[ADMIN] Lista produtos")
async def ver_produtos(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    if not db["products"]:
        await interaction.response.send_message("📦 Nenhum produto cadastrado.", ephemeral=True)
        return
    embed = discord.Embed(title="📦 Produtos cadastrados", color=discord.Color.blurple())
    for pid, product in list(db["products"].items())[:20]:
        embed.add_field(
            name=f"{pid} - {product['name']}",
            value=f"{money(float(product['price']))} • Estoque: **{int(product.get('stock', 0))}**",
            inline=False,
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="remover-produto", description="[ADMIN] Remove produto pelo ID")
async def remover_produto(interaction: discord.Interaction, id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    removed = db["products"].pop(id.upper(), None)
    save_db(guild_id, db)
    await update_store_message(interaction.guild)
    await interaction.response.send_message("✅ Produto removido." if removed else "🚫 Produto não encontrado.", ephemeral=True)


@bot.tree.command(name="ativar-produto", description="[ADMIN] Ativa produto na loja")
async def ativar_produto(interaction: discord.Interaction, id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    product = db["products"].get(id.upper())
    if not product:
        await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
        return
    product["active"] = True
    save_db(guild_id, db)
    await update_store_message(interaction.guild)
    await interaction.response.send_message("✅ Produto ativado.", ephemeral=True)


@bot.tree.command(name="desativar-produto", description="[ADMIN] Desativa produto na loja")
async def desativar_produto(interaction: discord.Interaction, id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    product = db["products"].get(id.upper())
    if not product:
        await interaction.response.send_message("🚫 Produto não encontrado.", ephemeral=True)
        return
    product["active"] = False
    save_db(guild_id, db)
    await update_store_message(interaction.guild)
    await interaction.response.send_message("✅ Produto desativado.", ephemeral=True)


@bot.tree.command(name="config-entrega", description="[ADMIN] Configura entrega de produto")
async def config_entrega(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    if not db["products"]:
        await interaction.response.send_message("📦 Cadastre um produto primeiro.", ephemeral=True)
        return
    await interaction.response.send_message("Escolha o produto para configurar entrega:", view=DeliverySelectView(guild_id), ephemeral=True)


@bot.tree.command(name="cadastarpix", description="[ADMIN] Cadastra chave Pix")
async def cadastarpix(interaction: discord.Interaction, chave: str, nome: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["pix"] = {"key": chave.strip(), "name": nome.strip(), "updated_at": now()}
    save_db(guild_id, db)
    await interaction.response.send_message("✅ Pix cadastrado com sucesso.", ephemeral=True)


@bot.tree.command(name="categoriavendas", description="[ADMIN] Define categoria dos canais de pedido")
async def categoriavendas(interaction: discord.Interaction, categoria: discord.CategoryChannel):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["sales_category_id"] = categoria.id
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Categoria de vendas configurada: **{categoria.name}**.", ephemeral=True)


@bot.tree.command(name="categoriaticket", description="[ADMIN] Define categoria dos tickets")
async def categoriaticket(interaction: discord.Interaction, categoria: discord.CategoryChannel):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["ticket_category_id"] = categoria.id
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Categoria de tickets configurada: **{categoria.name}**.", ephemeral=True)


@bot.tree.command(name="cargoticket", description="[ADMIN] Define cargo que atende tickets")
async def cargoticket(interaction: discord.Interaction, cargo: discord.Role):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["ticket_role_id"] = cargo.id
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Cargo de ticket configurado: {cargo.mention}.", ephemeral=True)


@bot.tree.command(name="cargovendas", description="[ADMIN] Define cargo que atende vendas")
async def cargovendas(interaction: discord.Interaction, cargo: discord.Role):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["sales_role_id"] = cargo.id
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Cargo de vendas configurado: {cargo.mention}.", ephemeral=True)


@bot.tree.command(name="setlogs", description="[ADMIN] Define canal de logs")
async def setlogs(interaction: discord.Interaction, canal: discord.TextChannel):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["logs_channel_id"] = canal.id
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Logs configurados em {canal.mention}.", ephemeral=True)


@bot.tree.command(name="postar-loja", description="[ADMIN] Abre modal para postar loja")
async def postar_loja(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    await interaction.response.send_modal(StoreModal())


@bot.tree.command(name="editar-ticket", description="[ADMIN] Configura painel de ticket")
async def editar_ticket(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    await interaction.response.send_modal(TicketPanelModal())


@bot.tree.command(name="ticket", description="[ADMIN] Posta painel de ticket")
async def ticket_cmd(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    # Monta o select com as opções deste servidor
    options = db["settings"].get("ticket_options") or ["Suporte geral", "Dúvidas", "Pagamento"]
    select_options = [discord.SelectOption(label=o[:100], value=o[:100], emoji="🎫") for o in options[:25]]

    view = discord.ui.View(timeout=None)

    class DynamicTicketSelect(discord.ui.Select):
        def __init__(self):
            super().__init__(placeholder="Selecione uma categoria de suporte", options=select_options, custom_id="v5:ticket_reason")

        async def callback(self, interaction: discord.Interaction):
            gid = get_guild_id(interaction)
            ddb = load_db(gid)
            opts = ddb["settings"].get("ticket_options") or ["Suporte geral", "Dúvidas", "Pagamento"]
            reason = self.values[0] if self.values[0] in opts else opts[0]
            for t in ddb["tickets"].values():
                if int(t["user_id"]) == interaction.user.id and t["status"] == "open":
                    await interaction.response.send_message(f"⚠️ Você já tem um ticket aberto: <#{t['channel_id']}>.", ephemeral=True)
                    return
            channel = await create_ticket_channel(interaction, reason, gid)
            if channel:
                await interaction.response.send_message(f"✅ Ticket criado: {channel.mention}", ephemeral=True)
            else:
                await interaction.response.send_message("🚫 Não consegui criar o ticket.", ephemeral=True)

    view.add_item(DynamicTicketSelect())
    await interaction.channel.send(embed=ticket_embed(db), view=view)
    await interaction.response.send_message("✅ Painel de ticket postado.", ephemeral=True)


@bot.tree.command(name="add-cupom", description="[ADMIN] Cria cupom")
@app_commands.choices(
    tipo=[
        app_commands.Choice(name="porcentagem", value="porcentagem"),
        app_commands.Choice(name="fixo", value="fixo"),
    ]
)
async def add_cupom(interaction: discord.Interaction, codigo: str, tipo: app_commands.Choice[str], valor: float, duracao: str = "0", usos: int = 0):
    if not await admin_only(interaction):
        return
    try:
        seconds = parse_duration(duracao)
    except ValueError as error:
        await interaction.response.send_message(f"🚫 {error}", ephemeral=True)
        return
    expires_at = (now_dt() + timedelta(seconds=seconds)).isoformat(timespec="seconds") if seconds else None
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    code = codigo.upper().strip()
    db["coupons"][code] = {
        "code": code,
        "type": tipo.value,
        "value": round(valor, 2),
        "uses_left": usos if usos > 0 else 0,
        "expires_at": expires_at,
        "created_at": now(),
    }
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Cupom `{code}` criado.", ephemeral=True)


@bot.tree.command(name="remover-cupom", description="[ADMIN] Remove cupom")
async def remover_cupom(interaction: discord.Interaction, codigo: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    removed = db["coupons"].pop(codigo.upper().strip(), None)
    save_db(guild_id, db)
    await interaction.response.send_message("✅ Cupom removido." if removed else "🚫 Cupom não encontrado.", ephemeral=True)


@bot.tree.command(name="ver-cupons", description="[ADMIN] Lista cupons")
async def ver_cupons(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    if not db["coupons"]:
        await interaction.response.send_message("🎟️ Nenhum cupom cadastrado.", ephemeral=True)
        return
    embed = discord.Embed(title="🎟️ Cupons", color=discord.Color.gold())
    for code, coupon in list(db["coupons"].items())[:20]:
        expires = "Nunca" if not coupon.get("expires_at") else coupon["expires_at"][:16].replace("T", " ")
        uses = "Ilimitado" if int(coupon.get("uses_left", 0)) == 0 else str(coupon["uses_left"])
        embed.add_field(name=code, value=f"{coupon['type']} • {coupon['value']} • Expira: {expires} • Usos: {uses}", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="pix-pendentes", description="[ADMIN] Lista pedidos pendentes")
async def pix_pendentes(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    pending = [order for order in db["pending_orders"] if order["status"] in {"created", "pix_generated"}]
    if not pending:
        await interaction.response.send_message("📭 Nenhum pedido pendente.", ephemeral=True)
        return
    embed = discord.Embed(title="💠 Pedidos pendentes", color=discord.Color.blurple())
    for order in pending[-10:]:
        embed.add_field(name=f"{order['id']} - {money(float(order['total']))}", value=f"{order['buyer']} • {order['status']}", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="ver-pedido", description="[ADMIN] Ver detalhes de um pedido")
async def ver_pedido(interaction: discord.Interaction, pedido_id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    order = find_order(db, pedido_id) or next((item for item in db["orders"] if item["id"].upper() == pedido_id.upper()), None)
    if not order:
        await interaction.response.send_message("🚫 Pedido não encontrado.", ephemeral=True)
        return
    await interaction.response.send_message(embed=order_embed(order, f"📦 Pedido {order['id']}", f"Status: `{order['status']}`"), ephemeral=True)


@bot.tree.command(name="set-estoque-alerta", description="[ADMIN] Define alerta de estoque baixo")
async def set_estoque_alerta(interaction: discord.Interaction, quantidade: int):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    db["settings"]["stock_alert"] = max(0, quantidade)
    save_db(guild_id, db)
    await interaction.response.send_message(f"✅ Alerta de estoque baixo definido para **{max(0, quantidade)}**.", ephemeral=True)


@bot.tree.command(name="aprovar-pix", description="[ADMIN] Aprova pedido e entrega")
async def aprovar_pix(interaction: discord.Interaction, pedido_id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    order = find_order(db, pedido_id)
    if not order:
        await interaction.response.send_message("🚫 Pedido não encontrado.", ephemeral=True)
        return
    if order["status"] == "paid":
        await interaction.response.send_message("🚫 Pedido já aprovado.", ephemeral=True)
        return
    if order["status"] == "cancelled":
        await interaction.response.send_message("🚫 Pedido cancelado.", ephemeral=True)
        return

    deliveries = []
    for item in order["items"]:
        product = db["products"].get(item["product_id"])
        if not product:
            await interaction.response.send_message(f"🚫 Produto {item['name']} não encontrado.", ephemeral=True)
            return
        if int(product.get("stock", 0)) < int(item["quantity"]):
            await interaction.response.send_message(f"📦 Estoque insuficiente para **{item['name']}**.", ephemeral=True)
            return
        if not product.get("delivery"):
            await interaction.response.send_message(f"⚠️ **{item['name']}** não tem entrega configurada.", ephemeral=True)
            return
        deliveries.append((item, product["delivery"]))

    for item, _delivery in deliveries:
        db["products"][item["product_id"]]["stock"] = int(db["products"][item["product_id"]].get("stock", 0)) - int(item["quantity"])

    order["status"] = "paid"
    order["approved_at"] = now()
    order["approved_by"] = str(interaction.user)
    db["orders"].append(order)
    user = get_user(db, int(order["buyer_id"]))
    user.setdefault("history", []).append(order)

    if order.get("coupon"):
        coupon = db["coupons"].get(order["coupon"]["code"])
        if coupon and int(coupon.get("uses_left", 0)) > 0:
            coupon["uses_left"] = int(coupon["uses_left"]) - 1
            if coupon["uses_left"] == 0:
                coupon["uses_left"] = -1

    save_db(guild_id, db)
    await update_store_message(interaction.guild)

    alert_limit = int(db["settings"].get("stock_alert", 0))
    if alert_limit > 0:
        for item, _delivery in deliveries:
            product = db["products"].get(item["product_id"])
            if product and int(product.get("stock", 0)) <= alert_limit:
                await send_log(
                    interaction.guild,
                    discord.Embed(
                        title="⚠️ Estoque baixo",
                        description=f"**{product['name']}** está com **{int(product.get('stock', 0))}** unidades.",
                        color=discord.Color.orange(),
                    ),
                )

    embed = discord.Embed(
        title="✅ Pedido entregue",
        description="Seu pagamento foi aprovado e o produto foi liberado.",
        color=discord.Color.green(),
    )
    embed.add_field(name="Pedido", value=f"`{order['id']}`", inline=True)
    embed.add_field(name="Valor", value=money(float(order["total"])), inline=True)
    embed.add_field(name="Data e hora", value=br_datetime(), inline=False)
    for item, delivery in deliveries:
        embed.add_field(name=f"Entrega - {item['name']}", value=f"```{delivery}```", inline=False)
    image = next((item.get("image") for item in order["items"] if item.get("image")), "")
    if image:
        embed.set_thumbnail(url=image)
    embed.set_footer(text="Avalie sua compra usando os botões abaixo.")

    dm_ok = True
    try:
        buyer = await bot.fetch_user(int(order["buyer_id"]))
        await buyer.send(embed=embed, view=RatingView(order["id"], guild_id))
    except discord.Forbidden:
        dm_ok = False

    if order.get("channel_id"):
        channel = interaction.guild.get_channel(int(order["channel_id"])) if interaction.guild else None
        if isinstance(channel, discord.TextChannel):
            await channel.send("✅ Pedido aprovado e entrega enviada no privado." if dm_ok else "⚠️ Pedido aprovado, mas não consegui enviar DM ao cliente.")
            asyncio.create_task(delete_channel_countdown(channel, "Pedido aprovado e finalizado."))

    await send_log(interaction.guild, discord.Embed(title="✅ Pedido aprovado", description=f"Pedido `{order['id']}` - {money(float(order['total']))}", color=discord.Color.green()))
    await interaction.response.send_message("✅ Pix aprovado. Entrega enviada no privado." if dm_ok else "⚠️ Pix aprovado, mas a DM do cliente está fechada.", ephemeral=True)


@bot.tree.command(name="cancelar-pix", description="[ADMIN] Cancela pedido")
async def cancelar_pix(interaction: discord.Interaction, pedido_id: str):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    order = find_order(db, pedido_id)
    if not order:
        await interaction.response.send_message("🚫 Pedido não encontrado.", ephemeral=True)
        return
    if order["status"] == "paid":
        await interaction.response.send_message("🚫 Pedido já aprovado.", ephemeral=True)
        return
    order["status"] = "cancelled"
    order["cancelled_at"] = now()
    order["cancelled_by"] = str(interaction.user)
    save_db(guild_id, db)
    await send_log(interaction.guild, discord.Embed(title="❌ Pedido cancelado", description=f"Pedido `{order['id']}`", color=discord.Color.red()))
    await interaction.response.send_message("✅ Pedido cancelado.", ephemeral=True)


@bot.tree.command(name="painel", description="[ADMIN] Painel administrativo")
async def painel(interaction: discord.Interaction):
    if not await admin_only(interaction):
        return
    guild_id = get_guild_id(interaction)
    db = load_db(guild_id)
    revenue = sum(float(order["total"]) for order in db["orders"])
    products_count, total_stock = store_counts(db)
    ratings = db["ratings"]
    avg = sum(int(r["stars"]) for r in ratings) / len(ratings) if ratings else 0
    embed = discord.Embed(title="⚙️ Painel", color=discord.Color.gold())
    embed.add_field(name="Produtos ativos", value=str(products_count), inline=True)
    embed.add_field(name="Estoque total", value=str(total_stock), inline=True)
    embed.add_field(name="Pedidos pagos", value=str(len(db["orders"])), inline=True)
    embed.add_field(name="Rendimento", value=money(revenue), inline=True)
    embed.add_field(name="Avaliação média", value=f"{avg:.1f}/5 ⭐", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("Crie o arquivo .env com DISCORD_TOKEN=seu_token")

bot.run(token)