# Bildirim tercihleri ve dış kanallar (Faz 1 spesifikasyonu)

Durum: **Faz 1 uygulandı (2026-11-29).** Özet `AGENTS.md` §4.5.0'da. Uygulamada netleşenler: `cancelTransfer`'ın ödenmemiş (WITHDRAWN) iptali de `TRANSFER_CANCELLED`; müşteriye `TRANSFER_ACCEPTED`'de kendi metni ("Transfer Confirmed"); Telegram mesajında transfer linki butonu ("View Transfer", alıcının dili); kurallar cache'lenmiyor (gönderim başına iki küçük sorgu); kanal adı/sırası API'de düzenlenebilir, ekranda sadece aktiflik anahtarı var. Sonradan eklenen olaylar (migration `0028`, değerlendirme, AGENTS.md §4.3.4): `RATING_REQUEST` (CUSTOMER) ve `LOW_RATING` (ADMIN/STAFF/OPERATOR), varsayılan push + e-posta, zorunlu kanal yok.

Amaç: her kullanıcı hangi olayda hangi kanaldan (push, e-posta, Telegram, WhatsApp) bildirim alacağını seçer; admin olayların rol/kanal kurallarını ve kanalların açıklığını yönetir.

## 1. Kararlar

| Konu | Karar |
|---|---|
| Modeller | `NotificationChannel`, `NotificationEvent` (`rules` JSON), `UserNotificationSetting` |
| Olay/kanal kayıtları | Migration ile gelir, sabit `code`'lu. ADMIN düzenler, **ekleyemez/silemez**. STAFF salt okur. |
| Kanal açıklığı | Sadece `NotificationChannel.is_active` (genel). **State'te bildirimle ilgili hiçbir alan yok.** **PUSH ve EMAIL hiç kapatılamaz.** |
| Yapılandırma eksik | Gerekli `.env` değeri boşsa kanal `is_active` olsa da kullanılamaz; admin ekranında "yapılandırılmamış" uyarısı |
| Olay pasif (`is_active=false`) | Push, mail, Telegram, WhatsApp gitmez, zorunluluk biter. Uygulama içi bildirim (liste + WebSocket) kalır. Misafir de mail almaz. |
| Misafir (`is_guest`) | Olay aktif ve CUSTOMER kuralda varsa her olayda mail; tercih ekranı yok |
| Faz 1 olayları | `TRANSFER_ACCEPTED`, `TRANSFER_CANCELLED` (sürücüden atamanın kaldırılması da `TRANSFER_CANCELLED`, ayrı olay yok) |
| WhatsApp | Sadece kanal kaydı (pasif). Gönderim kodu Meta Business hesabı açılınca (Faz 2) |
| `sendNotification` (admin duyurusu) | Değişmez: uygulama içi + push, tercihlerden etkilenmez |
| Telegram/WhatsApp metni | Şablonlar sonra (iki kanal aynı şablonu kullanacak). Faz 1'de geçici: bildirimin başlık + metni (alıcının dili) + transfer linki |
| Mevcut kullanıcılar | Tercih kaydı açılmaz, olayın `default` kanalları geçerli |

## 2. Modeller

### `NotificationChannel`
`code` (unique: `PUSH`, `EMAIL`, `TELEGRAM`, `WHATSAPP`), `name` (modeltranslation en/tr/de/ru), `is_active`, `order`.
Başlangıç: PUSH ✓, EMAIL ✓ (ikisi kilitli), TELEGRAM ✗, WHATSAPP ✗.

### `NotificationEvent`
`code` (unique), `name`, `description` (modeltranslation), `is_active`, `order`, `rules` (jsonb):

```json
{
  "ADMIN": {"allowed": ["PUSH", "EMAIL", "TELEGRAM", "WHATSAPP"], "required": ["PUSH", "EMAIL"], "default": ["PUSH", "EMAIL"]}
}
```

Kaydederken doğrulama (`ERR030`): geçerli roller, var olan kanal kodları, `required ⊆ default ⊆ allowed`, `required ⊆ {PUSH, EMAIL}`. `rules`'ta olmayan rol olayı görmez ve **hiç** almaz (uygulama içi dahil).

### `UserNotificationSetting`
`user` (CASCADE), `event` (PROTECT), `channel` (PROTECT), `is_enabled`; unique (`user`, `event`, `channel`). Sadece kullanıcının değiştirdiği tercihler. Artık izinli olmayan kanalın kaydı yok sayılır.

### Diğer
`User.telegram_chat_id` (null). Telegram bağlantı kodu tek kullanımlık ve süreli (JWT veya cache).

## 3. Gönderim kararı (`utils.get_channels`)

Alıcı × olay × kanal için sırayla:
1. Olay pasif → sadece uygulama içi bildirim.
2. Rol `rules`'ta yok → hiçbir şey.
3. Kanal `allowed`'da değil / pasif / yapılandırılmamış → o kanal yok.
4. Misafir → sadece EMAIL.
5. Kanal `required` → gönder.
6. Kullanıcı tercihi varsa o, yoksa `default`.
7. TELEGRAM için `telegram_chat_id` dolu olmalı.

`notify_users` bunu kullanır; kurallar cache'lenir, güncellenince temizlenir. `create_notifications` push'u parametreyle alır.

## 4. Başlangıç kuralları

| Olay | Rol | allowed | required | default |
|---|---|---|---|---|
| TRANSFER_ACCEPTED | ADMIN, STAFF, OPERATOR | PUSH, EMAIL, TELEGRAM, WHATSAPP | PUSH, EMAIL | PUSH, EMAIL |
| TRANSFER_ACCEPTED | CUSTOMER | PUSH, EMAIL, TELEGRAM, WHATSAPP | EMAIL | PUSH, EMAIL |
| TRANSFER_CANCELLED | ADMIN, STAFF | PUSH, EMAIL, TELEGRAM, WHATSAPP | — | PUSH, EMAIL |
| TRANSFER_CANCELLED | OPERATOR, DRIVER | PUSH, EMAIL, TELEGRAM, WHATSAPP | PUSH | PUSH, EMAIL |
| TRANSFER_CANCELLED | CUSTOMER | PUSH, EMAIL, TELEGRAM, WHATSAPP | EMAIL | PUSH, EMAIL |

Davranış değişikliği (onaylandı): iptalde katılımcılara `transfer_cancelled` maili gider (bugün gitmiyor); `TRANSFER_ACCEPTED`'de müşteri push da alır (bugün sadece mail).

## 5. Backend işleri

- Modeller + migration (başlangıç kayıtları), `User.telegram_chat_id`, enum'lar.
- `notify_users` → `get_channels`; `notify_transfer_accepted` (admin/operatör kopyası ve müşteri maili kurallardan geçer); `cancel_transfer` ve `remove_transfer_driver` → `TRANSFER_CANCELLED` + `transfer_cancelled` maili (`refund_amount`).
- GraphQL kullanıcı: `notificationPreferences` (görebildiği olaylar; kanal başına `available` / `required` / `enabled`; Telegram bağlı mı), `updateNotificationPreference(eventCode, channelCode, enabled)`, `connectTelegram` (→ `t.me/<bot>?start=<kod>`), `disconnectTelegram`.
- GraphQL admin: `notificationChannels`, `notificationEvents` (ADMIN, STAFF); `updateNotificationChannel` (`is_active`, ad, sıra; PUSH/EMAIL kapatılamaz), `updateNotificationEvent` (`is_active`, ad/açıklama, `rules`) sadece ADMIN.
- Telegram webhook `POST /telegram-webhook/` (`X-Telegram-Bot-Api-Secret-Token`): `/start <kod>` → `chat_id` kaydı + "bağlandı" mesajı; geçersiz kodda uyarı; 403 (bot engellendi) → `chat_id` temizlenir.
- `tasks.send_telegram` (microservice'e; hata loglanır).
- `.env`: `TELEGRAM_BOT_USERNAME` (doluysa yapılandırılmış), `TELEGRAM_WEBHOOK_SECRET`.
- Hata kodları: `ERR066` zorunlu kanal kapatılamaz, `ERR067` kanal bu olay/rol için kullanılamaz, `ERR068` Telegram bağlı değil.
- Çeviri (bot mesajları `.po`), ~15–18 test, `AGENTS.md`.

## 6. Microservice işleri

- `/telegram/sendMessage` (`chat_id`, metin, buton linki); token microservice ayarlarında.
- `setWebhook` için bir kerelik komut/not.

## 7. Frontend işleri

Ayarlar → Bildirimler sekmesinin alt sekmeleri:

| Rol | Alt sekmeler |
|---|---|
| CUSTOMER, DRIVER, OPERATOR | Bildirimler (mevcut liste) · Tercihler |
| ADMIN, STAFF | Bildirimler · Tercihler · Kurallar |

- **Tercihler:** olay × kanal matrisi (mobilde olay kartı), sadece `available` kanallar; zorunlu kanal açık + pasif + kilit ikonu ve açıklama; Telegram kartı (bağla / kaldır, bağlı değilse Telegram anahtarları pasif); anında kayıt.
- **Kurallar:** kanallar (anahtar, sıra; PUSH/EMAIL kilitli; yapılandırılmamış uyarısı) ve olay kartları (aktif, 4 dilde ad/açıklama, rol × kanal matrisi: izinli / zorunlu / varsayılan). STAFF salt okunur.
- Codegen, 4 dil metinleri, hata kodları, `frontend_structure.md`.

## 8. Kapsam dışı

WhatsApp gönderimi (Faz 2), Telegram/WhatsApp şablonları, diğer olaylar (atama, durum, mesaj, bahşiş, iade) ve mail şablonları (Faz 3).

## 9. Tahmin

Backend ~3 gün, frontend ~2 gün, microservice ~0,5 gün.
