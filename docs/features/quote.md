# Quote stickers and `/text` captions

Two commands in one feature (`stickerbot/features/quote/`). Both turn a message into a static sticker in the
main pack.

## `/quote` (members)

Reply to a text message with `/quote` (optionally `/quote 😂` to choose the sticker's emoji; any other
words are ignored). The bot draws a dark chat bubble: the sender's round avatar bottom-left (their profile
photo, else a coloured disc with initials), their name in their Telegram colour, and the text in white. Emoji,
CJK, Arabic and Hebrew are drawn with fallback fonts. Bold, italic and links are drawn as plain text.

* The sticker is added to the main pack and sent back, **silently, as a reply** to the quoted message (a reply
  to your command when the text came from a message in another chat). In the group the command only gets
  reactions (👀 while working, 👍 when added); a repeat of a quote that exists just posts the existing sticker.
* What is quoted: a selection you made with Telegram's reply-with-quote wins; otherwise the whole text, or the
  caption of a photo or video. Messages without text (stickers, bare photos, polls, service messages) get a short
  explanation. For a forwarded message the original author is credited. Channel posts and anonymous admins use the
  chat's title.
* **Spoilers** are hidden: every character inside a spoiler becomes a block (`▒`). A manual selection can never
  reveal a spoilered part of the original. The spoiler words reach neither the picture nor the search index.
* Long texts are cut with an ellipsis (about 13 lines at the smallest font).
* Members may make `QUOTE_PER_HOUR` quotes an hour (trusted users and the owner are not limited). In a private
  chat `/quote` is for trusted users only.
* Telegram may make the bot wait before it can add stickers (flood control); if the wait is an hour-scale one the
  requester is told once, and the quote arrives when the add goes through.
* The sticker is the same as any other in the pack: `❌`/`/undo`/`/remove` take it out, a removed quote is never
  added again, and when it is removed every copy the bot posted in the last 48 hours is deleted from the chat.

### Privacy note

A quote freezes a name, an avatar picture and some words into a sticker in a pack that anyone with the pack link
can open. The avatar is fetched when the quote is made (kept in memory for 24 hours, never written to disk; the
sticker itself holds only the small round picture). The author's name and the text (spoilers removed) are stored
in the catalogue as the sticker's caption, for the bot's own search and gallery; they are never sent to Telegram
as sticker keywords.

## `/text` (trusted users)

Reply to a photo, an image file (PNG, JPEG, WEBP) or a static sticker:

`/text [raw:] [top:|center:|bottom:] your words`

The words are drawn meme-style (white, black outline, up to 3 lines, at most 36 % of the height, upper-cased
unless `TEXT_UPPER=0`) on the picture, scaled to sticker size, and the result is added to the pack. The original
picture is never added by this command. Options come first and each kind only once: `raw:` skips the background
removal that photos otherwise get when the cutout feature is installed (a sticker is never cut); `top:`,
`center:`, `bottom:` (default) place the text. Animated and video stickers, GIFs, videos, custom emoji and
spoilered pictures are refused with a short explanation. The same words on the same picture in the same position
are one sticker; the `/text` result gets the usual reactions on your command (👍 added, 👌 already had it in a
private chat, 🙈 removed before, 👎 failed) and nothing is posted back. If the caption cannot be drawn the job
fails and nothing is added.

## Settings

See [`../env/quote.env`](../env/quote.env): `QUOTE_EMOJI`, `QUOTE_PER_HOUR`, `QUOTE_AVATAR`, `QUOTE_MIN_HEIGHT`,
`QUOTE_FONT_DIRS`, `TEXT_UPPER`.

## Needs in the image

Fonts `fonts-dejavu-core fonts-roboto-unhinted fonts-noto-color-emoji fonts-wqy-microhei` and `libfribidi0`
(Raqm shaping, for Arabic/Hebrew). At start-up the feature checks them and raises the alert `quote-fonts` when
one is missing (it still draws with fallback fonts).

## How it plugs in

A `/quote` job is a normal add job (`kind: media`) with `render: "quote"`; the `render` hook of this feature draws
the picture instead of downloading one (a core hook added for it), and look-alike detection is skipped for it.
`/text` is a `transform` hook (order 30, after cutout at 20). Posting the sticker back is an `outcome` hook; deleting
posts on removal is a `removed` hook. The only table is `quote_posts(chat_id, message_id, sticker_id, posted_at)`.
