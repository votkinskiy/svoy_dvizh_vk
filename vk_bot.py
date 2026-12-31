import asyncio
import logging
import os
import random
import sys
import time
from typing import Any, Dict, Optional

import aiohttp
from vkbottle import (
    BaseMiddleware,
    BaseStateGroup,
    Bot,
    Callback,
    Keyboard,
    KeyboardButtonColor,
    OpenLink,
    Text,
    VKAPIError,
)
from vkbottle.bot import Message, MessageEvent
from vkbottle.tools import DocMessagesUploader, PhotoMessageUploader
from vkbottle_types.events import GroupEventType

import database as db
import vk_webapp_server

# ================== НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ (BOTHOST.RU) ==================
VK_TOKEN = (os.getenv("VK_TOKEN") or os.getenv("VK_GROUP_TOKEN") or "").strip()
GROUP_ID = (os.getenv("GROUP_ID") or os.getenv("VK_GROUP_ID") or "").strip().lstrip("-")
VK_APP_ID = os.getenv("VK_APP_ID", "").strip()
VK_APP_SECRET = os.getenv("VK_APP_SECRET", "").strip()
_admin_env = os.getenv("ADMIN_IDS") or os.getenv("ADMIN_VK_ID") or ""
ADMIN_IDS = {int(x.strip()) for x in _admin_env.split(",") if x.strip().isdigit()}

# Монетизация (СБП в рублях)
VIP_PRICE_RUB = int(os.getenv("VIP_PRICE_RUB", "199"))
DAYPASS_PRICE_RUB = int(os.getenv("DAYPASS_PRICE_RUB", "49"))
BOOST_PRICE_RUB = int(os.getenv("BOOST_PRICE_RUB", "69"))
MEGA_PRICE_RUB = int(os.getenv("MEGA_PRICE_RUB", "99"))
SUPER_PRICE_RUB = int(os.getenv("SUPER_PRICE_RUB", "39"))

PAY_DETAILS = os.getenv(
    "PAY_DETAILS",
    "СБП: +7 (999) 000-00-00 (укажите реквизиты в ENV PAY_DETAILS)",
)

# Лимиты и таймеры
FREE_DAILY_RESPONSES = 7
FREE_MAX_EVENTS = 2
VIP_MAX_EVENTS = 5
REFS_PER_BOOST = 2
AUTO_DELETE_TTL = 85800      # 23 ч 50 мин (в пределах суточного лимита удаления ВК)
AUTO_REFRESH_INTERVAL = 60   # Автообновление главных меню раз в 60 сек

# Антиспам
MSG_COOLDOWN = 1.0
CB_COOLDOWN = 0.55

# Кнопки нижнего меню (короткие для мобильного ВК)
BTN_MENU = "🏠 Меню"
BTN_FEED = "🔥 Лента"
BTN_CREATE = "➕ Создать"
BTN_ROULETTE = "🎲 Рулетка"
BOTTOM_BUTTONS = {BTN_MENU, BTN_FEED, BTN_CREATE, BTN_ROULETTE}

# Категории (короткие и понятные — не обрезаются в 2 столбца на телефоне)
CATEGORIES = [
    ("💘 Знакомства", "dating"),
    ("🍺 По пиву", "beer"),
    ("🎬 Кино", "cinema"),
    ("🚗 Покатушки", "car"),
    ("💨 Кальян", "hookah"),
    ("☕ Кофе", "coffee"),
    ("🍕 Поесть", "food"),
    ("🎮 Катка", "game"),
    ("🚶 Погулять", "walk"),
    ("💬 Общение", "chat"),
]
CATEGORY_MAP = {code: label for label, code in CATEGORIES}

TIME_SLOTS = [
    ("⚡ Прямо сейчас (6 ч)", "now", 6),
    ("🌙 Сегодня вечером (12 ч)", "evening", 12),
    ("📅 Завтра (24 ч)", "tomorrow", 24),
]
TIME_MAP = {code: (label, hours) for label, code, hours in TIME_SLOTS}

FORMATS = [
    ("👤 1 на 1", "1on1"),
    ("👥 Компания", "group"),
]
FORMAT_MAP = {code: label for label, code in FORMATS}

ICEBREAKERS = [
    "Какой самый спонтанный поступок был за последний год?",
    "Если бы сегодня был идеальный вечер без бюджета — куда бы поехали?",
    "Топ-1 место в городе, которое ты советуешь всем знакомым?",
    "Кофе, чай или что покрепче — что спасает после долгого дня?",
    "Какой трек сейчас стоит на повторе?",
    "Во сколько обычно просыпается желание куда-то выбраться?",
]

ITEM_CATALOG = {
    "vip": ("👑 VIP-статус (30 дней)", VIP_PRICE_RUB),
    "daypass": ("⚡ Дневной пропуск (24ч)", DAYPASS_PRICE_RUB),
    "boost": ("🚀 Буст в ТОП (24ч)", BOOST_PRICE_RUB),
    "mega": ("📣 Мегафон на город + ТОП", MEGA_PRICE_RUB),
    "super": ("💌 Супер-отклик с текстом", SUPER_PRICE_RUB),
}

# Оперативные кэши
FSM_DATA: Dict[int, dict[str, Any]] = {}
USER_FEED_CTX: Dict[int, Dict[str, str]] = {}
USER_CITY_CHOICES: Dict[int, list[str]] = {}
PENDING_REFS: Dict[int, int] = {}
PENDING_DEEP_EVENT: Dict[int, int] = {}
PENDING_SUPER_TEXT: Dict[int, tuple[int, str]] = {}
LAST_MSG_TIME: Dict[int, float] = {}
LAST_CB_TIME: Dict[int, float] = {}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

if not VK_TOKEN:
    logging.error("Не задана переменная окружения VK_TOKEN! Укажите её в настройках bothost.ru.")
    sys.exit(1)

bot = Bot(token=VK_TOKEN)
photo_uploader = PhotoMessageUploader(bot.api)
doc_uploader = DocMessagesUploader(bot.api)


# ================== СОСТОЯНИЯ (FSM) ==================
class RegState(BaseStateGroup):
    NAME = "reg_name"
    AGE = "reg_age"
    CITY = "reg_city"
    BIO = "reg_bio"
    PHOTO = "reg_photo"


class EventState(BaseStateGroup):
    CITY = "ev_city"
    DESCRIPTION = "ev_desc"


class EditEventState(BaseStateGroup):
    DESCRIPTION = "edit_ev_desc"


class SuperRespState(BaseStateGroup):
    TEXT = "super_text"


class SearchState(BaseStateGroup):
    CITY = "search_city"


class AdminState(BaseStateGroup):
    BC_CITY = "bc_city"
    BC_TEXT = "bc_text"
    AD_CITY = "ad_city"
    AD_CAT = "ad_cat"
    AD_TEXT = "ad_text"


# ================== MIDDLEWARE (БАН + АНТИСПАМ) ==================
class MessageGuardMiddleware(BaseMiddleware[Message]):
    async def pre(self) -> None:
        uid = self.event.from_id
        if uid <= 0 or uid in ADMIN_IDS:
            return
        if await db.is_user_banned(uid):
            self.stop("User is banned")
            return
        now = time.monotonic()
        if now - LAST_MSG_TIME.get(uid, 0.0) < MSG_COOLDOWN:
            self.stop("Spam cooldown")
            return
        LAST_MSG_TIME[uid] = now


bot.labeler.message_view.register_middleware(MessageGuardMiddleware)


# ================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==================
def vk_link(user_id: int) -> str:
    return f"https://vk.com/id{user_id}"


def group_ref_link(ref_param: str) -> str:
    gid = GROUP_ID or "0"
    return f"https://vk.me/club{gid}?ref={ref_param}"


def format_time_left(expires_at: int) -> str:
    left = max(0, expires_at - int(time.time()))
    hours = left // 3600
    minutes = (left % 3600) // 60
    return f"{hours} ч {minutes} мин" if hours > 0 else f"{minutes} мин"


def bottom_menu_kb() -> str:
    kb = Keyboard(one_time=False, inline=False)
    kb.add(Text(BTN_MENU), color=KeyboardButtonColor.PRIMARY)
    kb.add(Text(BTN_FEED), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Text(BTN_CREATE), color=KeyboardButtonColor.SECONDARY)
    kb.add(Text(BTN_ROULETTE), color=KeyboardButtonColor.SECONDARY)
    return kb.get_json()


async def clear_state(user_id: int) -> None:
    FSM_DATA.pop(user_id, None)
    if await bot.state_dispenser.get(user_id):
        await bot.state_dispenser.delete(user_id)


async def send_msg(
    peer_id: int,
    text: str,
    keyboard: Optional[str] = None,
    attachment: Optional[str] = None,
) -> int:
    """Отправляет сообщение и возвращает conversation_message_id (cmid)."""
    try:
        res = await bot.api.messages.send(
            peer_ids=[peer_id],
            message=text,
            keyboard=keyboard,
            attachment=attachment,
            random_id=0,
        )
        if res and len(res) > 0:
            return res[0].conversation_message_id or 0
    except VKAPIError as e:
        logging.warning("VK send error to %s: %s", peer_id, e)
    return 0


async def edit_or_send(
    peer_id: int,
    text: str,
    keyboard: Optional[str] = None,
    attachment: Optional[str] = None,
    cmid: int = 0,
    on_main_menu: bool = False,
) -> int:
    """Редактирует текущее окно UI (если возможно), иначе отправляет новое."""
    if cmid > 0 and not attachment:
        try:
            await bot.api.messages.edit(
                peer_id=peer_id,
                conversation_message_id=cmid,
                message=text,
                keyboard=keyboard,
            )
            await db.set_user_ui(peer_id, cmid, 1 if on_main_menu else 0)
            return cmid
        except VKAPIError:
            pass

    new_cmid = await send_msg(peer_id, text, keyboard=keyboard, attachment=attachment)
    if new_cmid:
        await db.set_user_ui(peer_id, new_cmid, 1 if on_main_menu else 0)
    return new_cmid


async def send_expiring(
    peer_id: int,
    text: str,
    keyboard: Optional[str] = None,
    attachment: Optional[str] = None,
    ttl: int = AUTO_DELETE_TTL,
) -> int:
    """Отправляет уведомление и ставит его в очередь на автоудаление (23ч 50м)."""
    cmid = await send_msg(peer_id, text, keyboard=keyboard, attachment=attachment)
    if cmid:
        await db.schedule_delete(peer_id, cmid, delay_seconds=ttl)
    return cmid


async def safe_delete_cmid(peer_id: int, cmid: int) -> None:
    if not cmid:
        return
    try:
        await bot.api.messages.delete(peer_id=peer_id, cmids=[cmid], delete_for_all=True)
    except VKAPIError:
        pass


async def reupload_user_photo(message: Message) -> str:
    """Скачивает фото из сообщения и перезаливает от имени бота (с запасом на прямое вложение)."""
    if not message.attachments:
        return ""

    for att in message.attachments:
        photo = getattr(att, "photo", None)
        if not photo:
            continue

        # 1. Ищем прямую ссылку на самое большое фото (поддержка VK API 5.199+)
        url = ""
        orig = getattr(photo, "orig_photo", None)
        if orig and getattr(orig, "url", None):
            url = orig.url
        elif getattr(photo, "sizes", None):
            best = max(photo.sizes, key=lambda s: (s.width or 0) * (s.height or 0))
            url = getattr(best, "url", None) or getattr(best, "src", None) or ""

        # 2. Пробуем перезалить фото в альбом бота
        if url:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                        if resp.status == 200:
                            img_bytes = await resp.read()
                            return await photo_uploader.upload(img_bytes)
            except Exception as e:
                logging.error("Ошибка перезагрузки фото (проверьте право 'Фотографии' у токена): %s", e)

        # 3. Запасной вариант: сохраняем оригинальное вложение с access_key
        owner_id = getattr(photo, "owner_id", None)
        photo_id = getattr(photo, "id", None)
        access_key = getattr(photo, "access_key", None)
        if owner_id and photo_id:
            return f"photo{owner_id}_{photo_id}_{access_key}" if access_key else f"photo{owner_id}_{photo_id}"

    return ""


# ================== ГЛАВНОЕ МЕНЮ ==================
def main_menu_kb(city: str, city_events: int, radar_enabled: int, is_vip: bool, is_admin: bool) -> str:
    kb = Keyboard(inline=True)
    if VK_APP_ID:
        kb.add(OpenLink(f"https://vk.com/app{VK_APP_ID}", "🚀 Открыть «Свой Движ»"))
        kb.row()
    kb.add(Callback(f"🔥 Лента: {city[:18]} ({city_events})", {"cmd": "feed_my_city"}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("🔍 Города", {"cmd": "search_city"}), color=KeyboardButtonColor.SECONDARY)
    kb.add(Callback("🎲 Рулетка", {"cmd": "roulette"}), color=KeyboardButtonColor.SECONDARY)
    kb.row()
    kb.add(Callback("➕ Создать", {"cmd": "create_ev"}), color=KeyboardButtonColor.PRIMARY)
    kb.add(Callback("📋 Мои движи", {"cmd": "my_events"}), color=KeyboardButtonColor.SECONDARY)
    kb.row()
    radar_lbl = "🔔 Радар: ВКЛ" if radar_enabled else "🔕 Радар ВЫКЛ"
    kb.add(Callback(radar_lbl, {"cmd": "toggle_radar"}), color=KeyboardButtonColor.SECONDARY)
    kb.add(Callback("👤 Профиль", {"cmd": "my_profile"}), color=KeyboardButtonColor.SECONDARY)
    kb.row()
    kb.add(Callback("🎁 Друзья", {"cmd": "ref_menu"}), color=KeyboardButtonColor.SECONDARY)
    vip_lbl = "👑 Мой VIP" if is_vip else "👑 VIP-услуги"
    kb.add(Callback(vip_lbl, {"cmd": "vip_menu"}), color=KeyboardButtonColor.PRIMARY)
    if is_admin:
        kb.row()
        kb.add(Callback("⚙️ Админ-панель", {"cmd": "admin_panel"}), color=KeyboardButtonColor.NEGATIVE)
    return kb.get_json()


async def build_main_menu_payload(user: dict[str, Any]) -> tuple[str, str]:
    stats = await db.get_stats(user["city_lower"])
    now = int(time.time())
    is_vip = user.get("vip_until", 0) > now
    has_pass = user.get("day_pass_until", 0) > now

    badge = "  👑 VIP" if is_vip else ("  ⚡ 24ч-пропуск" if has_pass else "")
    text = (
        f"🔥 Свой Движ{badge}\n\n"
        f"👥 Участников: {stats['total_users']} • ⚡ Движей: {stats['total_events']}\n"
        f"📍 {user['city']}: {stats['city_users']} чел. • {stats['city_events']} движей\n\n"
        f"Что здесь можно делать:\n"
        f"🔥 Лента — смотри, кто и куда зовёт сегодня\n"
        f"➕ Создать — закинь свой план (сгорит по таймеру)\n"
        f"🎲 Рулетка — случайная идея на вечер\n"
        f"🔔 Радар — уведомления о новых планах рядом\n\n"
        f"Контакт в ЛС открывается только при взаимном согласии."
    )
    kb = main_menu_kb(user["city"], stats["city_events"], user["radar_enabled"], is_vip, user["user_id"] in ADMIN_IDS)
    return text, kb


async def show_main_menu(user_id: int, cmid: int = 0) -> None:
    user = await db.get_user(user_id)
    if not user:
        await show_welcome(user_id)
        return
    text, kb = await build_main_menu_payload(user)
    await edit_or_send(user_id, text, keyboard=kb, cmid=cmid, on_main_menu=True)


# ================== ПРИВЕТСТВИЕ И РЕГИСТРАЦИЯ ==================
async def show_welcome(user_id: int) -> None:
    await clear_state(user_id)
    stats = await db.get_stats()
    kb = Keyboard(inline=True)
    if VK_APP_ID:
        kb.add(OpenLink(f"https://vk.com/app{VK_APP_ID}", "🚀 Открыть приложение «Свой Движ»"))
        kb.row()
    kb.add(Callback("📝 Создать анкету в чате", {"cmd": "start_reg"}), color=KeyboardButtonColor.POSITIVE)
    await send_msg(
        user_id,
        f"🔥 Добро пожаловать в «Свой Движ»!\n"
        f"👥 С нами уже {stats['total_users']} чел.\n\n"
        f"Не с кем погулять, попить кофе, сходить в кино или покататься вечером? "
        f"Здесь находят компанию для живых встреч прямо сегодня.\n\n"
        f"Что можно делать в боте:\n"
        f"• 🔥 Лента города — смотри, кто и куда зовёт сегодня\n"
        f"• ➕ Свой движ — закинь свой план (он сам сгорит по таймеру)\n"
        f"• 🎲 Рулетка — случайная идея на вечер\n"
        f"• 🔔 Радар — уведомления о новых планах рядом\n"
        f"• 🤝 Безопасно — ссылка на ЛС открывается только при взаимном согласии\n\n"
        f"Нажмите кнопку ниже — заполним короткую анкету за 30 секунд 👇",
        keyboard=kb.get_json(),
    )


async def start_registration(user_id: int) -> None:
    await clear_state(user_id)
    FSM_DATA[user_id] = {}
    await bot.state_dispenser.set(user_id, RegState.NAME)
    await send_msg(
        user_id,
        "📝 Создание анкеты\n\n"
        "Шаг 1/5: Как вас зовут?",
    )


async def finish_registration(user_id: int, photo_attach: str) -> None:
    data = FSM_DATA.get(user_id, {})
    ref_id = PENDING_REFS.pop(user_id, 0)
    ref_result = await db.upsert_user(
        user_id=user_id,
        name=data["name"],
        age=data["age"],
        city=data["city"],
        bio=data["bio"],
        photo_attach=photo_attach,
        referrer_id=ref_id,
    )
    await clear_state(user_id)
    asyncio.create_task(notify_referrer(ref_result))

    await send_msg(user_id, "✅ Анкета готова! Нижнее меню закреплено 👇", keyboard=bottom_menu_kb())
    deep_ev_id = PENDING_DEEP_EVENT.pop(user_id, 0)
    if deep_ev_id:
        await show_single_event_card(user_id, deep_ev_id)
    else:
        await show_main_menu(user_id)


async def notify_referrer(ref_result: dict[str, Any]) -> None:
    if not ref_result.get("credited"):
        return
    ref_id = ref_result["referrer_id"]
    count = ref_result["new_count"]

    if ref_result.get("earned_boost"):
        if ref_result.get("auto_boosted_event"):
            text = (
                f"🎉 По вашей ссылке зарегистрировался друг! (+2 к карме 🏆)\n"
                f"Всего приглашено: {count} чел.\n\n"
                f"🚀 Награда активирована автоматически: ваш движ "
                f"«{ref_result['auto_boosted_event']}» поднят в ТОП ленты на 24 часа!"
            )
        else:
            text = (
                f"🎉 По вашей ссылке зарегистрировался друг! (+2 к карме 🏆)\n"
                f"Всего приглашено: {count} чел.\n\n"
                f"🎁 Вам начислен 1 бесплатный буст в ТОП (24ч)!\n"
                f"Используйте его в разделе «📋 Мои движи»."
            )
    else:
        left = REFS_PER_BOOST - (count % REFS_PER_BOOST)
        text = (
            f"🎉 По вашей ссылке зарегистрировался друг! (+2 к карме 🏆)\n"
            f"Всего приглашено: {count} чел.\n"
            f"До бесплатного буста в ТОП осталось пригласить ещё {left} чел."
        )
    await send_expiring(ref_id, text)


# ================== СОЗДАНИЕ ДВИЖА ==================
async def open_create_event(user_id: int, cmid: int = 0) -> None:
    user = await db.get_user(user_id)
    if not user:
        await show_welcome(user_id)
        return

    is_vip = await db.is_user_vip(user_id)
    active_events = await db.get_user_active_events(user_id)
    limit = VIP_MAX_EVENTS if is_vip else FREE_MAX_EVENTS
    if len(active_events) >= limit:
        kb = Keyboard(inline=True)
        kb.add(Callback("📋 Мои движи", {"cmd": "my_events"}))
        kb.row()
        kb.add(Callback("👑 Подключить VIP", {"cmd": "vip_menu"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        await edit_or_send(
            user_id,
            f"⚠️ Достигнут лимит активных движей ({limit}).\nЗакончите старый или подключите VIP!",
            keyboard=kb.get_json(),
            cmid=cmid,
        )
        return

    await clear_state(user_id)
    FSM_DATA[user_id] = {}

    kb = Keyboard(inline=True)
    for i, (label, code) in enumerate(CATEGORIES):
        kb.add(Callback(label, {"cmd": "ev_cat", "c": code}))
        if i % 2 == 1:
            kb.row()
    kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)

    await edit_or_send(
        user_id,
        "➕ Новый движ • Шаг 1/5\n\nЧем займёмся сегодня?",
        keyboard=kb.get_json(),
        cmid=cmid,
    )


async def notify_radar(
    city: str,
    event_id: int,
    author_id: int,
    category: str,
    category_code: str = "all",
) -> None:
    subscribers = await db.get_radar_subscribers(
        city.lower(), exclude_user_id=author_id, category_code=category_code
    )
    kb = Keyboard(inline=True)
    if VK_APP_ID:
        kb.add(OpenLink(f"https://vk.com/app{VK_APP_ID}#ev_{event_id}", "👀 Открыть в приложении"))
    else:
        kb.add(Callback("👀 Посмотреть движ", {"cmd": "open_ev", "id": event_id}), color=KeyboardButtonColor.PRIMARY)
    text = f"🔔 Новый движ в городе {city}!\nФормат: {category}"
    for uid in subscribers:
        await send_expiring(uid, text, keyboard=kb.get_json())
        await asyncio.sleep(0.06)


async def notify_payment_admin(pay_id: int, user_id: int, item_type: str, amount_rub: int) -> None:
    title = ITEM_CATALOG.get(item_type, (item_type, amount_rub))[0]
    user = await db.get_user(user_id)
    kb_adm = Keyboard(inline=True)
    kb_adm.add(Callback("✅ Одобрить", {"cmd": "adm_pay_ok", "id": pay_id}), color=KeyboardButtonColor.POSITIVE)
    kb_adm.add(Callback("❌ Отклонить", {"cmd": "adm_pay_no", "id": pay_id}), color=KeyboardButtonColor.NEGATIVE)
    adm_text = (
        f"💳 Новая заявка на оплату #{pay_id} (из Mini App)\n\n"
        f"От: {user['name'] if user else 'Пользователь'} ({vk_link(user_id)})\n"
        f"Услуга: {title}\nСумма: {amount_rub} ₽"
    )
    for adm in ADMIN_IDS:
        await send_expiring(adm, adm_text, keyboard=kb_adm.get_json())


async def notify_report_admin(
    reporter_id: int,
    target_user_id: int,
    event_id: int,
    total_reports: int,
    desc: str = "",
) -> None:
    if total_reports < 2:
        return
    kb_b = Keyboard(inline=True)
    kb_b.add(Callback("⛔ Забанить автора", {"cmd": "adm_ban", "id": target_user_id}), color=KeyboardButtonColor.NEGATIVE)
    for adm in ADMIN_IDS:
        await send_expiring(
            adm,
            f"⚠️ Жалобы на пользователя {vk_link(target_user_id)} (движ #{event_id})\n"
            f"Всего жалоб: {total_reports}\nТекст: «{desc[:120]}»",
            keyboard=kb_b.get_json(),
        )


async def fire_megaphone(event_id: int) -> int:
    ev = await db.get_event_by_id(event_id)
    if not ev:
        return 0
    await db.boost_event(event_id, hours=24)
    recipients = await db.get_city_users_for_megaphone(ev["city_lower"], exclude_user_id=ev["author_id"])
    kb = Keyboard(inline=True)
    kb.add(Callback("🔥 Открыть движ", {"cmd": "open_ev", "id": event_id}), color=KeyboardButtonColor.POSITIVE)
    text = (
        f"📣 МЕГАФОН • {ev['city']}!\n\n"
        f"{ev['category']} | {ev['format_type']}\n"
        f"💬 «{ev['description']}»\n"
        f"👤 Зовёт: {ev['name']}, {ev['age']}"
    )
    sent = 0
    for uid in recipients:
        if await send_expiring(uid, text, keyboard=kb.get_json()):
            sent += 1
        await asyncio.sleep(0.06)
    return sent


# ================== МОИ ДВИЖИ ==================
async def render_my_events(user_id: int, cmid: int = 0) -> None:
    events = await db.get_user_active_events(user_id)
    kb = Keyboard(inline=True)

    if not events:
        kb.add(Callback("➕ Создать движ", {"cmd": "create_ev"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        text = "📋 У вас сейчас нет активных движей."
    else:
        now = int(time.time())
        lines = ["📋 Ваши активные движи\n"]
        for i, ev in enumerate(events, 1):
            left = format_time_left(ev["expires_at"])
            top_mark = " 🚀 [ТОП]" if ev.get("boosted_until", 0) > now else ""
            lines.append(
                f"{i}. {ev['category']}{top_mark} ({ev['city']}) — {left}\n"
                f"   «{ev['description']}»"
            )
            kb.add(Callback(f"⚙️ Управлять #{i}", {"cmd": "manage_ev", "id": ev["id"]}))
            kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        text = "\n".join(lines)

    await edit_or_send(user_id, text, keyboard=kb.get_json(), cmid=cmid)


async def render_manage_event(user_id: int, event_id: int, cmid: int = 0) -> None:
    ev = await db.get_event_by_id(event_id)
    if not ev or ev["author_id"] != user_id or not ev["is_active"]:
        await render_my_events(user_id, cmid=cmid)
        return

    now = int(time.time())
    left = format_time_left(ev["expires_at"])
    share_link = group_ref_link(f"ev_{ev['id']}_{user_id}")

    kb = Keyboard(inline=True)
    if ev.get("boosted_until", 0) <= now:
        kb.add(Callback(f"🚀 Поднять в ТОП ({BOOST_PRICE_RUB} ₽)", {"cmd": "pay_menu", "t": "boost", "id": ev["id"]}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
    kb.add(Callback(f"📣 Мегафон на город ({MEGA_PRICE_RUB} ₽)", {"cmd": "pay_menu", "t": "mega", "id": ev["id"]}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("✏️ Текст", {"cmd": "edit_ev", "id": ev["id"]}))
    kb.add(Callback("🏁 Закончить", {"cmd": "ask_fin", "id": ev["id"]}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("🗑 Удалить", {"cmd": "ask_del", "id": ev["id"]}), color=KeyboardButtonColor.NEGATIVE)
    kb.add(Callback("↩️ Назад", {"cmd": "my_events"}))

    text = (
        f"⚙️ Управление движем\n\n"
        f"🔥 {ev['category']} ({ev['city']})\n"
        f"⏳ Осталось: {left}\n"
        f"💬 «{ev['description']}»\n\n"
        f"📤 Ссылка, чтобы позвать друзей в этот движ:\n{share_link}"
    )
    await edit_or_send(user_id, text, keyboard=kb.get_json(), cmid=cmid)


# ================== ЛЕНТА, ФИЛЬТР, РУЛЕТКА ==================
def format_event_caption(ev: dict[str, Any]) -> str:
    now = int(time.time())
    left = format_time_left(ev["expires_at"])
    top_badge = "🚀 ТОП-ДВИЖ\n" if ev.get("boosted_until", 0) > now else ""
    vip_crown = " 👑" if ev.get("vip_until", 0) > now else ""
    karma = ev.get("karma", 0)
    karma_str = f" • 🏆 {karma}" if karma > 0 else ""
    bio_line = f"\n📝 В анкете: «{ev['bio']}»" if ev.get("bio") else ""

    return (
        f"{top_badge}"
        f"🔥 {ev['category']} | {ev['format_type']}\n"
        f"📍 {ev['city']} • {ev['time_label']}\n"
        f"⏳ Исчезнет через: {left}\n\n"
        f"💬 План: «{ev['description']}»\n\n"
        f"👤 Автор: {ev['name']}, {ev['age']}{vip_crown}{karma_str}"
        f"{bio_line}"
    )


async def open_feed(user_id: int, index: int = 0) -> None:
    ctx = USER_FEED_CTX.get(user_id)
    if not ctx:
        user = await db.get_user(user_id)
        ctx = {"city": user["city"] if user else "Онлайн", "cat": "all"}
        USER_FEED_CTX[user_id] = ctx

    city_query = ctx["city"]
    cat_code = ctx.get("cat", "all")
    events = await db.get_feed_events(user_id, city_query, category_code=cat_code)
    city_title = city_query.strip().title()

    if not events or index >= len(events):
        kb = Keyboard(inline=True)
        if cat_code != "all":
            kb.add(Callback("🌟 Все категории", {"cmd": "set_cat", "c": "all"}))
            kb.row()
        kb.add(Callback("➕ Создать", {"cmd": "create_ev"}), color=KeyboardButtonColor.PRIMARY)
        kb.add(Callback("🎲 Рулетка", {"cmd": "roulette"}))
        kb.row()
        kb.add(Callback("🔍 Города", {"cmd": "search_city"}))
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        cat_note = f" в категории «{CATEGORY_MAP.get(cat_code, '')}»" if cat_code != "all" else ""
        await edit_or_send(
            user_id,
            f"🏜 В городе {city_title}{cat_note} сейчас нет новых движей.\n\nСоздайте свой или испытайте удачу в рулетке!",
            keyboard=kb.get_json(),
        )
        return

    ev = events[index]
    caption = format_event_caption(ev)

    kb = Keyboard(inline=True)
    if ev["author_id"] == user_id:
        kb.add(Callback("🏁 Закончить", {"cmd": "ask_fin", "id": ev["id"]}), color=KeyboardButtonColor.POSITIVE)
        kb.add(Callback("➡️ Дальше", {"cmd": "feed_next", "i": index + 1}))
        kb.row()
        kb.add(Callback("🎯 Фильтр", {"cmd": "filter_menu"}))
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
    else:
        kb.add(Callback("🤝 Я в деле", {"cmd": "join_ev", "id": ev["id"], "i": index}), color=KeyboardButtonColor.POSITIVE)
        kb.add(Callback("➡️ Дальше", {"cmd": "feed_next", "i": index + 1}))
        kb.row()
        kb.add(Callback("💌 Супер-отклик (с текстом)", {"cmd": "super_ev", "id": ev["id"]}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("🎯 Фильтр", {"cmd": "filter_menu"}))
        kb.add(Callback("⚠️ Жалоба", {"cmd": "report_ev", "id": ev["id"], "i": index}), color=KeyboardButtonColor.NEGATIVE)
        kb.row()
        kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))

    await edit_or_send(
        user_id,
        caption,
        keyboard=kb.get_json(),
        attachment=ev.get("photo_attach") or None,
    )


async def show_single_event_card(user_id: int, event_id: int, is_roulette: bool = False) -> None:
    ev = await db.get_event_by_id(event_id)
    if not ev or not ev["is_active"] or ev["expires_at"] <= int(time.time()):
        kb = Keyboard(inline=True)
        kb.add(Callback("🔥 Открыть ленту", {"cmd": "feed_my_city"}), color=KeyboardButtonColor.POSITIVE)
        kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        await edit_or_send(user_id, "⏳ Этот движ уже завершён или сгорел по таймеру.", keyboard=kb.get_json())
        return

    prefix = "🎲 СЛУЧАЙНЫЙ ДВИЖ\n" if is_roulette else ""
    caption = prefix + format_event_caption(ev)

    kb = Keyboard(inline=True)
    if ev["author_id"] == user_id:
        kb.add(Callback("🏁 Закончить движ", {"cmd": "ask_fin", "id": ev["id"]}), color=KeyboardButtonColor.POSITIVE)
    else:
        kb.add(Callback("🤝 Я в деле", {"cmd": "join_ev", "id": ev["id"], "i": 0}), color=KeyboardButtonColor.POSITIVE)
        kb.row()
        kb.add(Callback("💌 Супер-отклик (с текстом)", {"cmd": "super_ev", "id": ev["id"]}), color=KeyboardButtonColor.PRIMARY)
    if is_roulette:
        kb.row()
        kb.add(Callback("🎲 Крутить ещё раз", {"cmd": "roulette"}))
    kb.row()
    kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))

    await edit_or_send(
        user_id,
        caption,
        keyboard=kb.get_json(),
        attachment=ev.get("photo_attach") or None,
    )


async def open_roulette(user_id: int) -> None:
    user = await db.get_user(user_id)
    ev = await db.get_random_event(user_id, city_query=user["city"] if user else None)
    if not ev:
        kb = Keyboard(inline=True)
        kb.add(Callback("➕ Создать движ", {"cmd": "create_ev"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        await edit_or_send(
            user_id,
            "🎲 Сейчас нет доступных чужих движей для рулетки. Станьте первым — создайте свой!",
            keyboard=kb.get_json(),
        )
        return
    await show_single_event_card(user_id, ev["id"], is_roulette=True)


# ================== ОТКЛИКИ И СУПЕР-ОТКЛИК ==================
async def send_response_to_author(
    event: dict[str, Any],
    responder: dict[str, Any],
    response_id: int,
    is_super: bool = False,
    custom_text: str = "",
) -> None:
    kb = Keyboard(inline=True)
    kb.add(Callback("✅ Принять и открыть ЛС", {"cmd": "resp_ok", "id": response_id}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("❌ Отклонить", {"cmd": "resp_no", "id": response_id}), color=KeyboardButtonColor.NEGATIVE)

    header = "⚡💌 СУПЕР-ОТКЛИК на ваш движ!" if is_super else "📩 Новый отклик на ваш движ!"
    bio_line = f"\n📝 В анкете: «{responder['bio']}»" if responder.get("bio") else ""
    msg_line = f"\n\n💬 Личное сообщение:\n«{custom_text}»" if custom_text else ""

    text = (
        f"{header}\n\n"
        f"План: {event['category']} ({event['city']})\n\n"
        f"👤 {responder['name']}, {responder['age']} из г. {responder['city']}"
        f"{bio_line}{msg_line}\n\n"
        f"Если согласны — открою вам обоим прямую ссылку в личку."
    )
    await send_expiring(
        event["author_id"],
        text,
        keyboard=kb.get_json(),
        attachment=responder.get("photo_attach") or None,
    )


async def deliver_super_response(responder_id: int, event_id: int, custom_text: str) -> None:
    event = await db.get_event_by_id(event_id)
    responder = await db.get_user(responder_id)
    if not event or not responder or not event["is_active"]:
        await send_expiring(responder_id, "⏳ Движ уже закрылся до отправки супер-отклика.")
        return

    response_id = await db.add_response(event_id, responder_id, is_super=1, message_text=custom_text)
    if not response_id:
        await send_expiring(responder_id, "Вы уже откликались на этот движ ранее.")
        return

    await send_response_to_author(event, responder, response_id, is_super=True, custom_text=custom_text)
    kb = Keyboard(inline=True)
    kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))
    await send_expiring(
        responder_id,
        "⚡💌 Супер-отклик доставлен автору! Ваше сообщение выделено и точно не останется незамеченным.",
        keyboard=kb.get_json(),
    )


# ================== ПЛАТНЫЕ УСЛУГИ (СБП) ==================
async def render_vip_menu(user_id: int, cmid: int = 0) -> None:
    user = await db.get_user(user_id)
    now = int(time.time())
    is_vip = user and user.get("vip_until", 0) > now
    has_pass = user and user.get("day_pass_until", 0) > now

    status_lines = []
    if is_vip:
        status_lines.append(f"✅ VIP активен до {time.strftime('%d.%m.%Y', time.localtime(user['vip_until']))}")
    if has_pass:
        status_lines.append(f"⚡ 24ч-пропуск: осталось {format_time_left(user['day_pass_until'])}")
    status_block = ("\n".join(status_lines) + "\n\n") if status_lines else ""

    kb = Keyboard(inline=True)
    kb.add(Callback(f"👑 VIP (30 дн.) — {VIP_PRICE_RUB} ₽", {"cmd": "pay_menu", "t": "vip", "id": 0}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback(f"⚡ Пропуск 24ч — {DAYPASS_PRICE_RUB} ₽", {"cmd": "pay_menu", "t": "daypass", "id": 0}), color=KeyboardButtonColor.POSITIVE)
    kb.row()
    kb.add(Callback("🚀 ТОП / 📣 Мегафон для движа", {"cmd": "my_events"}))
    kb.row()
    kb.add(Callback("🏠 В меню", {"cmd": "menu"}))

    text = (
        f"👑 VIP и платные возможности\n\n"
        f"{status_block}"
        f"👑 VIP на 30 дней ({VIP_PRICE_RUB} ₽):\n"
        f"• Безлимит откликов (обычно {FREE_DAILY_RESPONSES}/день)\n"
        f"• До {VIP_MAX_EVENTS} активных движей одновременно\n"
        f"• 1 бесплатный 💌 Супер-отклик каждый день\n"
        f"• Корона 👑 рядом с именем\n\n"
        f"⚡ Дневной пропуск ({DAYPASS_PRICE_RUB} ₽):\n"
        f"• Снимает лимит откликов на 24 часа!\n\n"
        f"Также доступны 🚀 Буст в ТОП ({BOOST_PRICE_RUB} ₽), 📣 Мегафон ({MEGA_PRICE_RUB} ₽) и 💌 Супер-отклик ({SUPER_PRICE_RUB} ₽)."
    )
    await edit_or_send(user_id, text, keyboard=kb.get_json(), cmid=cmid)


async def show_payment_screen(user_id: int, item_type: str, target_id: int, cmid: int = 0) -> None:
    title, amount = ITEM_CATALOG[item_type]
    kb = Keyboard(inline=True)

    if item_type == "boost":
        user = await db.get_user(user_id)
        if user and user.get("free_boosts", 0) > 0:
            kb.add(
                Callback(f"🎁 Бесплатный буст ({user['free_boosts']} шт.)", {"cmd": "use_free_boost", "id": target_id}),
                color=KeyboardButtonColor.POSITIVE,
            )
            kb.row()

    kb.add(Callback("✅ Я оплатил", {"cmd": "rub_paid", "t": item_type, "id": target_id}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)

    text = (
        f"💳 Оплата по СБП\n\n"
        f"Услуга: {title}\n"
        f"К оплате: {amount} ₽\n\n"
        f"Реквизиты для перевода:\n{PAY_DETAILS}\n\n"
        f"💬 В комментарии к переводу укажите: {user_id}\n"
        f"(если банк не даёт указать комментарий — просто переведите и нажмите «Я оплатил»)"
    )
    await edit_or_send(user_id, text, keyboard=kb.get_json(), cmid=cmid)


async def fulfill_paid_item(user_id: int, item_type: str, target_id: int, extra_text: str = "") -> None:
    kb = Keyboard(inline=True)
    kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))

    if item_type == "vip":
        until = await db.grant_vip(user_id, days=30)
        date_str = time.strftime("%d.%m.%Y", time.localtime(until))
        await send_expiring(user_id, f"👑 VIP-статус активирован до {date_str}! Спасибо за поддержку.", keyboard=kb.get_json())
    elif item_type == "daypass":
        await db.grant_day_pass(user_id, hours=24)
        await send_expiring(user_id, "⚡ Дневной пропуск активирован! Безлимитные отклики открыты на 24 часа.", keyboard=kb.get_json())
    elif item_type == "boost":
        await db.boost_event(target_id, hours=24)
        await send_expiring(user_id, "🚀 Готово! Ваш движ поднят в ТОП ленты города на 24 часа.", keyboard=kb.get_json())
    elif item_type == "mega":
        sent_cnt = await fire_megaphone(target_id)
        await send_expiring(
            user_id,
            f"📣 Мегафон запущен! Ваш движ в ТОПе на 24ч, приглашение получили {sent_cnt} участников города.",
            keyboard=kb.get_json(),
        )
    elif item_type == "super":
        await deliver_super_response(user_id, target_id, extra_text)


# ================== АДМИН-ПАНЕЛЬ ==================
async def render_admin_panel(user_id: int, cmid: int = 0) -> None:
    stats = await db.get_stats()
    top_cities = await db.get_active_cities(limit=5)
    pending = await db.get_pending_payments()
    cities_str = "\n".join([f"• {c}: {cnt}" for c, cnt in top_cities]) or "Пока пусто"

    text = (
        f"⚙️ Админ-панель\n\n"
        f"👥 Пользователей: {stats['total_users']}\n"
        f"🔥 Активных движей: {stats['total_events']}\n"
        f"💳 Заявок на оплату: {len(pending)}\n\n"
        f"Топ городов сейчас:\n{cities_str}"
    )
    kb = Keyboard(inline=True)
    kb.add(Callback(f"💳 Заявки ({len(pending)})", {"cmd": "adm_pays"}), color=KeyboardButtonColor.PRIMARY)
    kb.add(Callback("📢 Рассылка", {"cmd": "adm_bc"}))
    kb.row()
    kb.add(Callback("🏪 Реклама", {"cmd": "adm_ads"}))
    kb.add(Callback("💾 Бэкап", {"cmd": "adm_backup"}))
    kb.row()
    kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))
    await edit_or_send(user_id, text, keyboard=kb.get_json(), cmid=cmid)


# ================== ОБРАБОТКА ВХОДЯЩИХ СООБЩЕНИЙ И FSM ==================
@bot.on.private_message(text=["Начать", "начать", "/start", "старт", "Старт"])
async def handle_start(message: Message) -> None:
    uid = message.from_id
    await clear_state(uid)

    # Разбираем реферальный параметр ВК (?ref=ref_123 или ?ref=ev_5_123)
    ref_arg = (message.ref or "").strip()
    if ref_arg.startswith("ref_"):
        ref_str = ref_arg[4:]
        if ref_str.isdigit() and int(ref_str) != uid:
            PENDING_REFS[uid] = int(ref_str)
    elif ref_arg.startswith("ev_"):
        parts = ref_arg.split("_")
        if len(parts) >= 2 and parts[1].isdigit():
            PENDING_DEEP_EVENT[uid] = int(parts[1])
        if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) != uid:
            PENDING_REFS[uid] = int(parts[2])

    user = await db.get_user(uid)
    if user:
        await send_msg(uid, "🔄 Меню обновлено 👇", keyboard=bottom_menu_kb())
        deep_ev = PENDING_DEEP_EVENT.pop(uid, 0)
        if deep_ev:
            await show_single_event_card(uid, deep_ev)
        else:
            await show_main_menu(uid)
    else:
        await show_welcome(uid)


@bot.on.private_message(text=["/admin", "админ", "Админ"])
async def handle_admin_cmd(message: Message) -> None:
    if message.from_id not in ADMIN_IDS:
        return
    await clear_state(message.from_id)
    await render_admin_panel(message.from_id)


@bot.on.private_message(text=list(BOTTOM_BUTTONS))
async def handle_bottom_buttons(message: Message) -> None:
    uid = message.from_id
    await clear_state(uid)
    user = await db.get_user(uid)
    if not user:
        await show_welcome(uid)
        return

    if message.text == BTN_MENU:
        await show_main_menu(uid)
    elif message.text == BTN_FEED:
        USER_FEED_CTX[uid] = {"city": user["city"], "cat": "all"}
        await open_feed(uid, index=0)
    elif message.text == BTN_CREATE:
        await open_create_event(uid)
    elif message.text == BTN_ROULETTE:
        await open_roulette(uid)


# --- Шаги регистрации ---
@bot.on.private_message(state=RegState.NAME)
async def reg_name(message: Message) -> None:
    uid = message.from_id
    name = (message.text or "").strip()
    if len(name) < 2 or len(name) > 30:
        await send_msg(uid, "❌ Введите корректное имя (от 2 до 30 символов):")
        return
    FSM_DATA.setdefault(uid, {})["name"] = name
    await bot.state_dispenser.set(uid, RegState.AGE)
    await send_msg(uid, "Шаг 2/5: Сколько вам лет? (число от 16 до 80)")


@bot.on.private_message(state=RegState.AGE)
async def reg_age(message: Message) -> None:
    uid = message.from_id
    text = (message.text or "").strip()
    if not text.isdigit() or not (16 <= int(text) <= 80):
        await send_msg(uid, "❌ Укажите возраст числом от 16 до 80:")
        return
    FSM_DATA.setdefault(uid, {})["age"] = int(text)
    await bot.state_dispenser.set(uid, RegState.CITY)
    await send_msg(uid, "Шаг 3/5: В каком вы городе?\nНапример: Воткинск, Ижевск, Москва")


@bot.on.private_message(state=RegState.CITY)
async def reg_city(message: Message) -> None:
    uid = message.from_id
    city = (message.text or "").strip()
    if len(city) < 2 or len(city) > 40:
        await send_msg(uid, "❌ Введите название города (от 2 до 40 символов):")
        return
    FSM_DATA.setdefault(uid, {})["city"] = city
    await bot.state_dispenser.set(uid, RegState.BIO)
    await send_msg(
        uid,
        "Шаг 4/5 (обязательно): Напишите короткий комментарий в анкету — кого ищете или чем любите заниматься.\n"
        "Например: «Ищу с кем попить кофе вечером» или «Люблю спонтанные покатушки».",
    )


@bot.on.private_message(state=RegState.BIO)
async def reg_bio(message: Message) -> None:
    uid = message.from_id
    bio = (message.text or "").strip()
    if len(bio) < 5 or len(bio) > 200:
        await send_msg(uid, "❌ Комментарий обязателен — напишите от 5 до 200 символов:")
        return
    FSM_DATA.setdefault(uid, {})["bio"] = bio
    await bot.state_dispenser.set(uid, RegState.PHOTO)

    kb = Keyboard(inline=True)
    kb.add(Callback("⏭ Пропустить (без фото)", {"cmd": "reg_skip_photo"}))
    await send_msg(
        uid,
        "Шаг 5/5 (по желанию): Отправьте ваше фото или нажмите кнопку ниже, чтобы продолжить без фото.",
        keyboard=kb.get_json(),
    )


@bot.on.private_message(state=RegState.PHOTO)
async def reg_photo(message: Message) -> None:
    uid = message.from_id
    photo_attach = await reupload_user_photo(message)
    if not photo_attach:
        kb = Keyboard(inline=True)
        kb.add(Callback("⏭ Пропустить (без фото)", {"cmd": "reg_skip_photo"}))
        await send_msg(uid, "❌ Отправьте именно фотографию или нажмите «Пропустить»:", keyboard=kb.get_json())
        return
    await finish_registration(uid, photo_attach)


# --- Шаги создания / редактирования движа ---
@bot.on.private_message(state=EventState.CITY)
async def ev_city_text(message: Message) -> None:
    uid = message.from_id
    city = (message.text or "").strip()
    if len(city) < 2 or len(city) > 40:
        await send_msg(uid, "❌ Введите корректное название города (от 2 до 40 символов):")
        return
    FSM_DATA.setdefault(uid, {})["city"] = city.title()
    await bot.state_dispenser.set(uid, EventState.DESCRIPTION)
    kb = Keyboard(inline=True)
    kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
    await send_msg(
        uid,
        f"✍️ Шаг 5/5 • Короткое описание ({city.title()})\nНапишите пару слов о плане (от 5 до 200 символов):",
        keyboard=kb.get_json(),
    )


@bot.on.private_message(state=EventState.DESCRIPTION)
async def ev_description_text(message: Message) -> None:
    uid = message.from_id
    desc = (message.text or "").strip()
    if len(desc) < 5 or len(desc) > 200:
        await send_msg(uid, "❌ Описание должно быть от 5 до 200 символов. Попробуйте ещё раз:")
        return

    data = FSM_DATA.get(uid, {})
    event_id = await db.create_event(
        author_id=uid,
        category=data["category"],
        category_code=data["category_code"],
        time_label=data["time_label"],
        duration_hours=data["duration_hours"],
        format_type=data["format_type"],
        city=data["city"],
        description=desc,
    )
    await clear_state(uid)
    asyncio.create_task(notify_radar(data["city"], event_id, uid, data["category"]))

    share_link = group_ref_link(f"ev_{event_id}_{uid}")
    kb = Keyboard(inline=True)
    kb.add(Callback(f"🚀 Поднять в ТОП ({BOOST_PRICE_RUB} ₽)", {"cmd": "pay_menu", "t": "boost", "id": event_id}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback(f"📣 Мегафон на город ({MEGA_PRICE_RUB} ₽)", {"cmd": "pay_menu", "t": "mega", "id": event_id}), color=KeyboardButtonColor.PRIMARY)
    kb.row()
    kb.add(Callback("🏁 Закончить", {"cmd": "ask_fin", "id": event_id}), color=KeyboardButtonColor.POSITIVE)
    kb.add(Callback("🗑 Удалить", {"cmd": "ask_del", "id": event_id}), color=KeyboardButtonColor.NEGATIVE)
    kb.row()
    kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))

    await edit_or_send(
        uid,
        f"✅ Движ опубликован в городе {data['city']}!\n\n"
        f"📤 Позвать друзей прямо в этот движ:\n{share_link}\n\n"
        f"Как только кто-то откликнется, вам сразу придёт его анкета.",
        keyboard=kb.get_json(),
    )


@bot.on.private_message(state=EditEventState.DESCRIPTION)
async def edit_ev_desc_text(message: Message) -> None:
    uid = message.from_id
    desc = (message.text or "").strip()
    if len(desc) < 5 or len(desc) > 200:
        await send_msg(uid, "❌ Описание должно быть от 5 до 200 символов:")
        return
    ev_id = FSM_DATA.get(uid, {}).get("edit_event_id", 0)
    await db.update_event_description(ev_id, uid, desc)
    await clear_state(uid)
    await render_manage_event(uid, ev_id)


# --- Поиск города и супер-отклик ---
@bot.on.private_message(state=SearchState.CITY)
async def search_city_text(message: Message) -> None:
    uid = message.from_id
    city = (message.text or "").strip()
    if len(city) < 2 or len(city) > 40:
        await send_msg(uid, "❌ Введите название города (от 2 до 40 символов):")
        return
    await clear_state(uid)
    USER_FEED_CTX[uid] = {"city": city, "cat": "all"}
    await open_feed(uid, index=0)


@bot.on.private_message(state=SuperRespState.TEXT)
async def super_resp_text(message: Message) -> None:
    uid = message.from_id
    text = (message.text or "").strip()
    if len(text) < 3 or len(text) > 120:
        await send_msg(uid, "❌ Сообщение должно быть от 3 до 120 символов. Попробуйте ещё раз:")
        return

    ev_id = FSM_DATA.get(uid, {}).get("super_event_id", 0)
    await clear_state(uid)

    if await db.can_use_vip_free_super(uid):
        await db.mark_vip_free_super_used(uid)
        await deliver_super_response(uid, ev_id, text)
        await show_main_menu(uid)
        return

    PENDING_SUPER_TEXT[uid] = (ev_id, text)
    await show_payment_screen(uid, "super", ev_id)


# --- Админские шаги (рассылка и реклама) ---
@bot.on.private_message(state=AdminState.BC_CITY)
async def adm_bc_city_text(message: Message) -> None:
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    city = (message.text or "").strip().lower()
    FSM_DATA.setdefault(uid, {})["bc_city"] = city
    await bot.state_dispenser.set(uid, AdminState.BC_TEXT)
    await send_msg(uid, f"✍️ Введите текст рассылки для города {city.title()}:")


@bot.on.private_message(state=AdminState.BC_TEXT)
async def adm_bc_text(message: Message) -> None:
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    bc_city = FSM_DATA.get(uid, {}).get("bc_city")
    text = (message.text or "").strip()
    await clear_state(uid)
    user_ids = await db.get_all_user_ids(city_lower=bc_city)
    sent = 0
    for target_uid in user_ids:
        if await send_expiring(target_uid, text):
            sent += 1
        await asyncio.sleep(0.06)
    await send_msg(uid, f"✅ Рассылка завершена. Доставлено: {sent} из {len(user_ids)}.")


@bot.on.private_message(state=AdminState.AD_CITY)
async def adm_ad_city_text(message: Message) -> None:
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    FSM_DATA.setdefault(uid, {})["ad_city"] = (message.text or "all").strip().lower()
    await bot.state_dispenser.set(uid, AdminState.AD_CAT)
    codes = ", ".join([code for _, code in CATEGORIES])
    await send_msg(uid, f"📂 Введите код категории ({codes}) или all для всех:")


@bot.on.private_message(state=AdminState.AD_CAT)
async def adm_ad_cat_text(message: Message) -> None:
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    FSM_DATA.setdefault(uid, {})["ad_cat"] = (message.text or "all").strip().lower()
    await bot.state_dispenser.set(uid, AdminState.AD_TEXT)
    await send_msg(uid, "✍️ Введите текст рекламы (например: В баре «Хмель» скидка 15% по промокоду ДВИЖ):")


@bot.on.private_message(state=AdminState.AD_TEXT)
async def adm_ad_text(message: Message) -> None:
    uid = message.from_id
    if uid not in ADMIN_IDS:
        return
    data = FSM_DATA.get(uid, {})
    await db.add_ad(data["ad_city"], data["ad_cat"], (message.text or "").strip())
    await clear_state(uid)
    await send_msg(uid, "✅ Рекламный блок добавлен!")


# --- Любое другое сообщение вне состояний ---
@bot.on.private_message()
async def fallback_message(message: Message) -> None:
    uid = message.from_id
    user = await db.get_user(uid)
    if not user:
        await show_welcome(uid)
    else:
        await show_main_menu(uid)


# ================== ОБРАБОТКА ВСЕХ INLINE-КНОПОК (CALLBACK) ==================
async def ack(event: MessageEvent, text: Optional[str] = None) -> None:
    try:
        if text:
            await event.show_snackbar(text[:90])
        else:
            await bot.api.messages.send_message_event_answer(
                event_id=event.event_id,
                user_id=event.user_id,
                peer_id=event.peer_id,
            )
    except VKAPIError:
        pass


@bot.on.raw_event(GroupEventType.MESSAGE_EVENT, dataclass=MessageEvent)
async def handle_callback(event: MessageEvent) -> None:
    uid = event.user_id
    cmid = event.conversation_message_id or 0
    payload = event.payload or {}
    cmd = payload.get("cmd", "")

    # Антиспам и бан
    if uid not in ADMIN_IDS:
        if await db.is_user_banned(uid):
            await ack(event, "⛔ Ваш аккаунт заблокирован.")
            return
        now = time.monotonic()
        if now - LAST_CB_TIME.get(uid, 0.0) < CB_COOLDOWN:
            await ack(event, "⏳ Не нажимайте так часто!")
            return
        LAST_CB_TIME[uid] = now

    # --- Базовые ---
    if cmd == "menu":
        await clear_state(uid)
        await ack(event)
        await show_main_menu(uid, cmid=cmid)

    elif cmd == "start_reg":
        await ack(event)
        await start_registration(uid)

    elif cmd == "reg_skip_photo":
        await ack(event, "Анкета сохранена без фото!")
        await finish_registration(uid, "")

    elif cmd == "toggle_radar":
        new_val = await db.toggle_radar(uid)
        await ack(event, "🔔 Радар включён!" if new_val else "🔕 Радар выключен.")
        await show_main_menu(uid, cmid=cmid)

    elif cmd == "my_profile":
        user = await db.get_user(uid)
        if not user:
            await ack(event, "Сначала пройдите регистрацию")
            return
        await ack(event)
        kb = Keyboard(inline=True)
        kb.add(Callback("✏️ Заполнить заново", {"cmd": "edit_profile"}))
        kb.row()
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        vip_badge = " 👑" if user.get("vip_until", 0) > int(time.time()) else ""
        text = (
            f"👤 Ваш профиль{vip_badge}\n\n"
            f"• Имя: {user['name']}, {user['age']}\n"
            f"• Город: {user['city']}\n"
            f"• Карма: 🏆 {user.get('karma', 0)} | Друзей: {user.get('referrals_count', 0)}\n"
            f"• О себе: «{user.get('bio') or 'Не указано'}»\n"
            f"• Страница: {vk_link(uid)}"
        )
        await edit_or_send(uid, text, keyboard=kb.get_json(), attachment=user.get("photo_attach") or None)

    elif cmd == "edit_profile":
        await ack(event)
        await start_registration(uid)

    # --- Создание движа ---
    elif cmd == "create_ev":
        await ack(event)
        await open_create_event(uid, cmid=cmid)

    elif cmd == "ev_cat":
        cat_code = payload["c"]
        FSM_DATA.setdefault(uid, {}).update(category=CATEGORY_MAP[cat_code], category_code=cat_code)
        await ack(event)
        kb = Keyboard(inline=True)
        for label, code, _ in TIME_SLOTS:
            kb.add(Callback(label, {"cmd": "ev_time", "t": code}))
            kb.row()
        kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
        await edit_or_send(uid, "⏰ Шаг 2/5 • Когда встречаемся?\nКарточка сама сгорит по таймеру.", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "ev_time":
        t_code = payload["t"]
        label, hours = TIME_MAP[t_code]
        FSM_DATA.setdefault(uid, {}).update(time_label=label, duration_hours=hours)
        await ack(event)
        kb = Keyboard(inline=True)
        for f_label, f_code in FORMATS:
            kb.add(Callback(f_label, {"cmd": "ev_fmt", "f": f_code}))
        kb.row()
        kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
        await edit_or_send(uid, "👥 Шаг 3/5 • Сколько человек ищете?", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "ev_fmt":
        f_code = payload["f"]
        FSM_DATA.setdefault(uid, {})["format_type"] = FORMAT_MAP[f_code]
        await bot.state_dispenser.set(uid, EventState.CITY)
        await ack(event)
        user = await db.get_user(uid)
        kb = Keyboard(inline=True)
        if user:
            kb.add(Callback(f"📍 Мой город: {user['city'][:20]}", {"cmd": "ev_city", "m": "my"}), color=KeyboardButtonColor.PRIMARY)
            kb.row()
        kb.add(Callback("🌐 Онлайн (вся страна)", {"cmd": "ev_city", "m": "online"}))
        kb.row()
        kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
        await edit_or_send(
            uid,
            "🏙 Шаг 4/5 • Город проведения\nНажмите кнопку или напишите название другого города в чат:",
            keyboard=kb.get_json(),
            cmid=cmid,
        )

    elif cmd == "ev_city":
        user = await db.get_user(uid)
        city = "Онлайн" if payload["m"] == "online" or not user else user["city"]
        FSM_DATA.setdefault(uid, {})["city"] = city
        await bot.state_dispenser.set(uid, EventState.DESCRIPTION)
        await ack(event)
        kb = Keyboard(inline=True)
        kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
        await edit_or_send(
            uid,
            f"✍️ Шаг 5/5 • Короткое описание ({city})\n"
            f"Напишите пару слов о плане (от 5 до 200 символов).\n"
            f"Например: «Еду в центр к 19:00, буду рад компании!»",
            keyboard=kb.get_json(),
            cmid=cmid,
        )

    # --- Мои движи, управление, завершение, удаление ---
    elif cmd == "my_events":
        await ack(event)
        await render_my_events(uid, cmid=cmid)

    elif cmd == "manage_ev":
        await ack(event)
        await render_manage_event(uid, int(payload["id"]), cmid=cmid)

    elif cmd == "edit_ev":
        ev_id = int(payload["id"])
        ev = await db.get_event_by_id(ev_id)
        if not ev or ev["author_id"] != uid or not ev["is_active"]:
            await ack(event, "Движ не найден.")
            return
        await ack(event)
        FSM_DATA[uid] = {"edit_event_id": ev_id}
        await bot.state_dispenser.set(uid, EditEventState.DESCRIPTION)
        kb = Keyboard(inline=True)
        kb.add(Callback("❌ Отмена", {"cmd": "my_events"}))
        await edit_or_send(
            uid,
            f"✏️ Редактирование плана\nТекущий текст: «{ev['description']}»\n\nОтправьте новое описание (5–200 символов):",
            keyboard=kb.get_json(),
            cmid=cmid,
        )

    elif cmd == "ask_fin":
        ev_id = int(payload["id"])
        ev = await db.get_event_by_id(ev_id)
        if not ev or ev["author_id"] != uid or not ev["is_active"]:
            await ack(event, "Этот движ уже завершён.")
            await render_my_events(uid, cmid=cmid)
            return
        await ack(event)
        kb = Keyboard(inline=True)
        kb.add(Callback("🏁 Закончить", {"cmd": "conf_fin", "id": ev_id}), color=KeyboardButtonColor.POSITIVE)
        kb.add(Callback("↩️ Отмена", {"cmd": "my_events"}))
        await edit_or_send(
            uid,
            f"🏁 Закончить движ?\n\n{ev['category']} ({ev['city']})\n«{ev['description']}»\n\n"
            f"Карточка сразу исчезнет из ленты города.",
            keyboard=kb.get_json(),
        )

    elif cmd == "conf_fin":
        ev_id = int(payload["id"])
        ok, ev, participants = await db.finish_event(ev_id, uid)
        if not ok:
            await ack(event, "Движ уже завершён.")
            return
        for p_uid in participants:
            kb_p = Keyboard(inline=True)
            kb_p.add(Callback("👍 Респект (+1 карма)", {"cmd": "respect", "id": uid}), color=KeyboardButtonColor.POSITIVE)
            await send_expiring(
                p_uid,
                f"🏁 Движ завершён!\nОрганизатор закрыл встречу: {ev['category']} ({ev['city']}).\n"
                f"Если встреча прошла круто — киньте респект организатору!",
                keyboard=kb_p.get_json(),
            )
        await ack(event, "🏁 Движ завершён!")
        kb = Keyboard(inline=True)
        kb.add(Callback("➕ Создать новый", {"cmd": "create_ev"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))
        await edit_or_send(uid, f"🏁 Движ «{ev['category']}» завершён и убран из ленты!", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "respect":
        target_id = int(payload["id"])
        if target_id != uid:
            await db.add_karma(target_id, 1)
        await ack(event, "👍 Респект отправлен!")
        await safe_delete_cmid(uid, cmid)

    elif cmd == "ask_del":
        ev_id = int(payload["id"])
        ev = await db.get_event_by_id(ev_id)
        if not ev or ev["author_id"] != uid:
            await ack(event, "Движ уже удалён.")
            return
        await ack(event)
        kb = Keyboard(inline=True)
        kb.add(Callback("✅ Удалить", {"cmd": "conf_del", "id": ev_id}), color=KeyboardButtonColor.NEGATIVE)
        kb.add(Callback("↩️ Оставить", {"cmd": "my_events"}))
        await edit_or_send(uid, f"🗑 Удалить движ «{ev['category']}»?", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "conf_del":
        ev_id = int(payload["id"])
        deleted = await db.delete_event(ev_id, uid)
        await ack(event, "🗑 Движ удалён." if deleted else "Уже удалён.")
        await render_my_events(uid, cmid=cmid)

    # --- Лента, поиск, фильтр, рулетка ---
    elif cmd == "feed_my_city":
        user = await db.get_user(uid)
        if not user:
            await ack(event)
            await show_welcome(uid)
            return
        USER_FEED_CTX[uid] = {"city": user["city"], "cat": "all"}
        await ack(event)
        await open_feed(uid, index=0)

    elif cmd == "feed_next":
        await ack(event)
        await open_feed(uid, index=int(payload["i"]))

    elif cmd == "open_ev":
        await ack(event)
        await show_single_event_card(uid, int(payload["id"]))

    elif cmd == "roulette":
        await ack(event)
        await open_roulette(uid)

    elif cmd == "search_city":
        await ack(event)
        await bot.state_dispenser.set(uid, SearchState.CITY)
        top_cities = await db.get_active_cities(limit=6)
        USER_CITY_CHOICES[uid] = [c[0] for c in top_cities]
        kb = Keyboard(inline=True)
        for i, (c_name, cnt) in enumerate(top_cities):
            kb.add(Callback(f"📍 {c_name[:10]} ({cnt})", {"cmd": "pick_city", "i": i}))
            if i % 2 == 1:
                kb.row()
        if len(top_cities) % 2 == 1:
            kb.row()
        kb.add(Callback("🌐 Онлайн", {"cmd": "pick_city", "i": -1}))
        kb.add(Callback("🏠 В меню", {"cmd": "menu"}))
        await edit_or_send(
            uid,
            "🔍 Поиск по городам\n\nВыберите город ниже или напишите название любого города в чат:",
            keyboard=kb.get_json(),
            cmid=cmid,
        )

    elif cmd == "pick_city":
        await clear_state(uid)
        idx = int(payload["i"])
        if idx == -1:
            city = "Онлайн"
        else:
            choices = USER_CITY_CHOICES.get(uid, [])
            city = choices[idx] if 0 <= idx < len(choices) else "Онлайн"
        USER_FEED_CTX[uid] = {"city": city, "cat": "all"}
        await ack(event)
        await open_feed(uid, index=0)

    elif cmd == "filter_menu":
        await ack(event)
        kb = Keyboard(inline=True)
        kb.add(Callback("🌟 Все категории", {"cmd": "set_cat", "c": "all"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        for i, (label, code) in enumerate(CATEGORIES):
            kb.add(Callback(label, {"cmd": "set_cat", "c": code}))
            if i % 2 == 1 and i < len(CATEGORIES) - 1:
                kb.row()
        await edit_or_send(uid, "🎯 Фильтр ленты\nВыберите категорию:", keyboard=kb.get_json())

    elif cmd == "set_cat":
        ctx = USER_FEED_CTX.get(uid)
        if not ctx:
            user = await db.get_user(uid)
            ctx = {"city": user["city"] if user else "Онлайн", "cat": "all"}
        ctx["cat"] = payload["c"]
        USER_FEED_CTX[uid] = ctx
        await ack(event)
        await open_feed(uid, index=0)

    # --- Отклики и Супер-отклик ---
    elif cmd == "join_ev":
        if not await db.has_unlimited_responses(uid):
            used = await db.count_daily_responses(uid)
            if used >= FREE_DAILY_RESPONSES:
                await ack(event, f"Лимит ({FREE_DAILY_RESPONSES}/день) исчерпан! Подключите 24ч-пропуск или VIP.")
                await render_vip_menu(uid)
                return

        ev_id = int(payload["id"])
        idx = int(payload.get("i", 0))
        ev = await db.get_event_by_id(ev_id)
        if not ev or not ev["is_active"]:
            await ack(event, "Этот движ уже закрыт.")
            await open_feed(uid, index=idx)
            return

        resp_id = await db.add_response(ev_id, uid)
        if not resp_id:
            await ack(event, "Вы уже откликались на этот движ.")
            await open_feed(uid, index=idx)
            return

        responder = await db.get_user(uid)
        await send_response_to_author(ev, responder, resp_id, is_super=False)
        await ack(event, "🤝 Отклик отправлен! Ждём ответа.")
        await open_feed(uid, index=idx)

    elif cmd == "super_ev":
        ev_id = int(payload["id"])
        if await db.has_responded(ev_id, uid):
            await ack(event, "Вы уже откликались на этот движ!")
            return
        await ack(event)
        FSM_DATA[uid] = {"super_event_id": ev_id}
        await bot.state_dispenser.set(uid, SuperRespState.TEXT)
        is_free = await db.can_use_vip_free_super(uid)
        note = "👑 Для вас сегодня БЕСПЛАТНО по VIP!" if is_free else f"Стоимость: {SUPER_PRICE_RUB} ₽ (СБП)."
        kb = Keyboard(inline=True)
        kb.add(Callback("❌ Отмена", {"cmd": "menu"}), color=KeyboardButtonColor.NEGATIVE)
        await edit_or_send(
            uid,
            f"⚡💌 Супер-отклик с личным сообщением\n\n{note}\n\n"
            f"Напишите короткое сообщение автору (до 120 символов):",
            keyboard=kb.get_json(),
        )

    elif cmd == "resp_ok":
        resp_id = int(payload["id"])
        resp = await db.get_response_details(resp_id)
        if not resp or resp["status"] != "pending":
            await ack(event, "Заявка уже обработана.")
            await safe_delete_cmid(uid, cmid)
            return

        await db.update_response_status(resp_id, "accepted")
        author = await db.get_user(resp["author_id"])
        responder = await db.get_user(resp["responder_id"])
        icebreaker = random.choice(ICEBREAKERS)
        ad_text = await db.get_matching_ad(resp["city_lower"], resp["category_code"])
        ad_block = f"\n\n🎁 {ad_text}" if ad_text else ""

        await ack(event, "🎉 Взаимно! Контакт открыт.")
        await safe_delete_cmid(uid, cmid)

        kb_a = Keyboard(inline=True)
        kb_a.add(OpenLink(vk_link(responder["user_id"]), f"💬 Написать {responder['name'][:20]}"))
        kb_a.row()
        kb_a.add(Callback("🏁 Закончить движ", {"cmd": "ask_fin", "id": resp["event_id"]}), color=KeyboardButtonColor.POSITIVE)
        await send_expiring(
            author["user_id"],
            f"🎉 Отлично, вы договорились!\n\n"
            f"Движ: {resp['category']}\n"
            f"Собеседник: {responder['name']}, {responder['age']}\n"
            f"Страница: {vk_link(responder['user_id'])}\n\n"
            f"💡 Тема для старта: {icebreaker}{ad_block}",
            keyboard=kb_a.get_json(),
        )

        kb_r = Keyboard(inline=True)
        kb_r.add(OpenLink(vk_link(author["user_id"]), f"💬 Написать {author['name'][:20]}"))
        await send_expiring(
            responder["user_id"],
            f"🎉 Ваш отклик приняли!\n\n"
            f"Движ: {resp['category']} ({resp['city']})\n"
            f"Организатор: {author['name']}, {author['age']}\n"
            f"Страница: {vk_link(author['user_id'])}\n\n"
            f"💡 Тема для старта: {icebreaker}{ad_block}",
            keyboard=kb_r.get_json(),
        )

    elif cmd == "resp_no":
        await db.update_response_status(int(payload["id"]), "declined")
        await ack(event, "Отклик отклонён.")
        await safe_delete_cmid(uid, cmid)

    elif cmd == "report_ev":
        ev_id = int(payload["id"])
        idx = int(payload.get("i", 0))
        ev = await db.get_event_by_id(ev_id)
        if ev:
            total = await db.add_report(uid, ev["author_id"], ev_id)
            if total >= 2:
                kb_b = Keyboard(inline=True)
                kb_b.add(Callback("⛔ Забанить автора", {"cmd": "adm_ban", "id": ev["author_id"]}), color=KeyboardButtonColor.NEGATIVE)
                for adm in ADMIN_IDS:
                    await send_expiring(
                        adm,
                        f"⚠️ Жалобы на пользователя {vk_link(ev['author_id'])}\n"
                        f"Всего жалоб: {total}\nТекст: «{ev['description']}»",
                        keyboard=kb_b.get_json(),
                    )
        await ack(event, "⚠️ Жалоба отправлена.")
        await open_feed(uid, index=idx)

    # --- Реферальная система ---
    elif cmd == "ref_menu":
        user = await db.get_user(uid)
        if not user:
            await ack(event)
            return
        await ack(event)
        refs_count = user.get("referrals_count", 0)
        free_boosts = user.get("free_boosts", 0)
        left = REFS_PER_BOOST - (refs_count % REFS_PER_BOOST)
        ref_link = group_ref_link(f"ref_{uid}")

        kb = Keyboard(inline=True)
        if free_boosts > 0:
            kb.add(Callback(f"🚀 Потратить буст ({free_boosts} шт.)", {"cmd": "my_events"}), color=KeyboardButtonColor.POSITIVE)
            kb.row()
        kb.add(Callback("🏠 В главное меню", {"cmd": "menu"}))

        text = (
            f"🎁 Приглашай друзей — получай ТОП бесплатно!\n\n"
            f"За каждых {REFS_PER_BOOST} друзей, которые заполнят анкету по твоей ссылке, "
            f"ты получаешь бесплатный буст в ТОП (24ч) + 2 к карме за каждого.\n\n"
            f"👥 Приглашено друзей: {refs_count}\n"
            f"🚀 До следующего буста: {left} из {REFS_PER_BOOST}\n"
            f"🎁 Бесплатных бустов в запасе: {free_boosts}\n\n"
            f"Твоя личная ссылка (перешли друзьям):\n{ref_link}"
        )
        await edit_or_send(uid, text, keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "use_free_boost":
        ok = await db.use_free_boost(uid, int(payload["id"]), hours=24)
        await ack(event, "🚀 Бесплатный буст активирован на 24ч!" if ok else "Нет бустов или движ закрыт.")
        await render_my_events(uid, cmid=cmid)

    # --- Платные услуги (СБП) ---
    elif cmd == "vip_menu":
        await ack(event)
        await render_vip_menu(uid, cmid=cmid)

    elif cmd == "pay_menu":
        await ack(event)
        await show_payment_screen(uid, payload["t"], int(payload["id"]), cmid=cmid)

    elif cmd == "rub_paid":
        item_type = payload["t"]
        target_id = int(payload["id"])
        title, amount = ITEM_CATALOG[item_type]

        extra_text = ""
        if item_type == "super":
            saved = PENDING_SUPER_TEXT.pop(uid, None)
            if saved and saved[0] == target_id:
                extra_text = saved[1]

        pay_id = await db.create_payment_request(uid, item_type, target_id, amount, extra_text)
        user = await db.get_user(uid)
        await ack(event, "Заявка отправлена на проверку!")

        kb_adm = Keyboard(inline=True)
        kb_adm.add(Callback("✅ Одобрить", {"cmd": "adm_pay_ok", "id": pay_id}), color=KeyboardButtonColor.POSITIVE)
        kb_adm.add(Callback("❌ Отклонить", {"cmd": "adm_pay_no", "id": pay_id}), color=KeyboardButtonColor.NEGATIVE)
        adm_text = (
            f"💳 Новая заявка на оплату #{pay_id}\n\n"
            f"От: {user['name'] if user else 'Пользователь'} ({vk_link(uid)})\n"
            f"Услуга: {title}\nСумма: {amount} ₽"
        )
        for adm in ADMIN_IDS:
            await send_expiring(adm, adm_text, keyboard=kb_adm.get_json())

        kb_u = Keyboard(inline=True)
        kb_u.add(Callback("🏠 В главное меню", {"cmd": "menu"}))
        await edit_or_send(
            uid,
            f"⏳ Заявка #{pay_id} отправлена администратору!\n"
            f"Как только перевод на {amount} ₽ будет проверен, «{title}» активируется автоматически.",
            keyboard=kb_u.get_json(),
            cmid=cmid,
        )

    # --- Админ-панель ---
    elif cmd == "admin_panel" and uid in ADMIN_IDS:
        await clear_state(uid)
        await ack(event)
        await render_admin_panel(uid, cmid=cmid)

    elif cmd == "adm_pays" and uid in ADMIN_IDS:
        await ack(event)
        pending = await db.get_pending_payments()
        if not pending:
            kb = Keyboard(inline=True)
            kb.add(Callback("⬅️ Назад", {"cmd": "admin_panel"}))
            await edit_or_send(uid, "💳 Ожидающих заявок нет.", keyboard=kb.get_json(), cmid=cmid)
            return
        for pay in pending:
            title = ITEM_CATALOG.get(pay["item_type"], (pay["item_type"], 0))[0]
            kb = Keyboard(inline=True)
            kb.add(Callback("✅ Одобрить", {"cmd": "adm_pay_ok", "id": pay["id"]}), color=KeyboardButtonColor.POSITIVE)
            kb.add(Callback("❌ Отклонить", {"cmd": "adm_pay_no", "id": pay["id"]}), color=KeyboardButtonColor.NEGATIVE)
            await send_expiring(
                uid,
                f"💳 Заявка #{pay['id']} • {pay['amount_rub']} ₽\n"
                f"От: {pay.get('name') or 'Юзер'} ({vk_link(pay['user_id'])})\nУслуга: {title}",
                keyboard=kb.get_json(),
            )

    elif cmd == "adm_pay_ok" and uid in ADMIN_IDS:
        pay_id = int(payload["id"])
        pay = await db.get_payment_request(pay_id)
        if not pay or pay["status"] != "pending":
            await ack(event, "Уже обработано.")
            return
        await db.update_payment_status(pay_id, "approved")
        await fulfill_paid_item(pay["user_id"], pay["item_type"], pay["target_id"], pay.get("extra_text", ""))
        await ack(event, "✅ Оплата подтверждена!")
        await edit_or_send(uid, f"✅ Заявка #{pay_id} одобрена ({pay['amount_rub']} ₽).", cmid=cmid)

    elif cmd == "adm_pay_no" and uid in ADMIN_IDS:
        pay_id = int(payload["id"])
        pay = await db.get_payment_request(pay_id)
        if not pay or pay["status"] != "pending":
            await ack(event, "Уже обработано.")
            return
        await db.update_payment_status(pay_id, "rejected")
        await send_expiring(pay["user_id"], f"❌ Заявка на оплату #{pay_id} отклонена. Перевод не найден.")
        await ack(event, "❌ Отклонено.")
        await edit_or_send(uid, f"❌ Заявка #{pay_id} отклонена.", cmid=cmid)

    elif cmd == "adm_bc" and uid in ADMIN_IDS:
        await ack(event)
        await bot.state_dispenser.set(uid, AdminState.BC_CITY)
        kb = Keyboard(inline=True)
        kb.add(Callback("🌍 Всем пользователям", {"cmd": "bc_all"}), color=KeyboardButtonColor.PRIMARY)
        kb.row()
        kb.add(Callback("❌ Отмена", {"cmd": "admin_panel"}))
        await edit_or_send(uid, "📢 Рассылка\nНажмите «Всем» или введите название города:", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "bc_all" and uid in ADMIN_IDS:
        await ack(event)
        FSM_DATA[uid] = {"bc_city": None}
        await bot.state_dispenser.set(uid, AdminState.BC_TEXT)
        kb = Keyboard(inline=True)
        kb.add(Callback("❌ Отмена", {"cmd": "admin_panel"}))
        await edit_or_send(uid, "✍️ Введите текст рассылки для ВСЕХ пользователей:", keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "adm_ads" and uid in ADMIN_IDS:
        await ack(event)
        ads = await db.get_all_ads()
        kb = Keyboard(inline=True)
        lines = ["🏪 Нативная реклама в мэтчах:\n"]
        if not ads:
            lines.append("Пока пусто.")
        for ad in ads[:7]:
            lines.append(f"• #{ad['id']} [{ad['city_lower']}/{ad['category_code']}]: {ad['ad_text'][:50]}")
            kb.add(Callback(f"🗑 Удалить #{ad['id']}", {"cmd": "del_ad", "id": ad["id"]}))
            kb.row()
        kb.add(Callback("➕ Добавить", {"cmd": "add_ad"}), color=KeyboardButtonColor.PRIMARY)
        kb.add(Callback("⬅️ Назад", {"cmd": "admin_panel"}))
        await edit_or_send(uid, "\n".join(lines), keyboard=kb.get_json(), cmid=cmid)

    elif cmd == "del_ad" and uid in ADMIN_IDS:
        await db.delete_ad(int(payload["id"]))
        await ack(event, "Реклама удалена.")
        await render_admin_panel(uid, cmid=cmid)

    elif cmd == "add_ad" and uid in ADMIN_IDS:
        await ack(event)
        await bot.state_dispenser.set(uid, AdminState.AD_CITY)
        await edit_or_send(uid, "🏙 Введите город для рекламы (например: воткинск) или all:", cmid=cmid)

    elif cmd == "adm_backup" and uid in ADMIN_IDS:
        await ack(event, "Отправляю базу...")
        if os.path.exists(db.DB_PATH):
            try:
                doc = await doc_uploader.upload(title="company_bot_vk.db", file_source=db.DB_PATH, peer_id=uid)
                await send_msg(uid, f"💾 Резервная копия БД ({time.strftime('%d.%m.%Y %H:%M')})", attachment=doc)
            except Exception as e:
                await send_msg(uid, f"Ошибка выгрузки бэкапа: {e}")

    elif cmd == "adm_ban" and uid in ADMIN_IDS:
        target_id = int(payload["id"])
        await db.set_ban(target_id, 1)
        await ack(event, f"Пользователь {target_id} забанен.")
        await safe_delete_cmid(uid, cmid)

    else:
        await ack(event)


# ================== ФОНОВЫЕ ЗАДАЧИ ==================
async def cleanup_loop() -> None:
    while True:
        try:
            closed = await db.deactivate_expired_events()
            if closed:
                logging.info("Деактивировано просроченных движей: %s", closed)

            due = await db.get_due_deletions(limit=100)
            if due:
                done_ids = []
                for item in due:
                    await safe_delete_cmid(item["peer_id"], item["cmid"])
                    done_ids.append(item["id"])
                    await asyncio.sleep(0.05)
                await db.remove_scheduled_deletions(done_ids)
        except Exception as e:
            logging.error("Ошибка фоновой очистки: %s", e)
        await asyncio.sleep(60)


async def auto_refresh_loop() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            users = await db.get_users_on_main_menu()
            for u in users:
                try:
                    text, kb = await build_main_menu_payload(u)
                    await bot.api.messages.edit(
                        peer_id=u["user_id"],
                        conversation_message_id=u["ui_cmid"],
                        message=text,
                        keyboard=kb,
                    )
                except VKAPIError as e:
                    # 909 — прошло 24ч, 15/912 — нет доступа или удалено
                    if e.code in (909, 15, 912, 924):
                        await db.set_user_ui(u["user_id"], 0, 0)
                await asyncio.sleep(0.08)
        except Exception as e:
            logging.error("Ошибка автообновления меню: %s", e)
        await asyncio.sleep(AUTO_REFRESH_INTERVAL)


async def on_startup() -> None:
    await db.init_db()
    logging.info("База данных ВК-бота: %s", db.DB_PATH)
    asyncio.create_task(cleanup_loop())
    asyncio.create_task(auto_refresh_loop())
    prices_rub = {
        "vip": VIP_PRICE_RUB,
        "daypass": DAYPASS_PRICE_RUB,
        "boost": BOOST_PRICE_RUB,
        "mega": MEGA_PRICE_RUB,
        "super": SUPER_PRICE_RUB,
    }
    await vk_webapp_server.start_vk_webapp_server(
        bot=bot,
        vk_app_id=VK_APP_ID,
        vk_app_secret=VK_APP_SECRET,
        group_id=GROUP_ID,
        pay_details=PAY_DETAILS,
        prices_rub=prices_rub,
        notify_radar_fn=notify_radar,
        send_response_fn=send_response_to_author,
        send_expiring_fn=send_expiring,
        notify_payment_fn=notify_payment_admin,
        notify_report_fn=notify_report_admin,
        notify_referrer_fn=notify_referrer,
    )
    logging.info("ВК-бот «Свой Движ» запущен! GROUP_ID=%s, VK_APP_ID=%s, Админы=%s", GROUP_ID, VK_APP_ID, ADMIN_IDS)


if __name__ == "__main__":
    bot.loop_wrapper.on_startup.append(on_startup())
    bot.run_forever()