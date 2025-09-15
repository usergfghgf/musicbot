# bot.py
import os
import re
import logging
import tempfile
import asyncio
import io # Used for in-memory file handling
from typing import List, Optional
from dataclasses import dataclass

import requests
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes

# --- Basic Setup ---
load_dotenv()
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# --- Data Classes ---
@dataclass
class Song:
    """A simple data structure to hold information about a song."""
    video_id: str
    title: str
    channel_name: str
    duration: str

# --- YouTube API Class ---
class YouTubeMusicAPI:
    """Handles all interactions with the YouTube API (via RapidAPI)."""
    def __init__(self, rapidapi_key: str):
        self.rapidapi_key = rapidapi_key
        self.base_url = "https://yt-api.p.rapidapi.com"
        self.headers = {
            'X-RapidAPI-Key': self.rapidapi_key,
            'X-RapidAPI-Host': 'yt-api.p.rapidapi.com'
        }
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=100, pool_maxsize=100)
        self.session.mount('https://', adapter)

    def _parse_song_item(self, item: dict) -> Optional[Song]:
        if item.get('type') != 'video':
            return None
        return Song(
            video_id=str(item.get('videoId', '')),
            title=str(item.get('title', 'Unknown Title')),
            channel_name=str(item.get('channelTitle', 'Unknown Channel')),
            duration=str(item.get('lengthText', '0:00'))
        )

    def search_songs(self, query: str, limit: int = 20) -> List[Song]:
        try:
            response = self.session.get(
                f"{self.base_url}/search",
                headers=self.headers,
                params={'query': query, 'type': 'video', 'limit': limit},
                timeout=15
            )
            response.raise_for_status()
            data = response.json().get('data', [])
            return [song for item in data if (song := self._parse_song_item(item))]
        except requests.exceptions.RequestException as e:
            logger.error(f"Search API request error: {e}")
            return []

    def get_related_videos(self, video_id: str, limit: int = 20) -> List[Song]:
        try:
            response = self.session.get(
                f"{self.base_url}/related",
                headers=self.headers,
                params={'id': video_id},
                timeout=15
            )
            response.raise_for_status()
            data = response.json().get('data', [])
            return [song for item in data if (song := self._parse_song_item(item))]
        except requests.exceptions.RequestException as e:
            logger.error(f"Related videos API error: {e}")
            return []

    def download_audio_to_memory(self, video_id: str, max_file_size: int = 50 * 1024 * 1024) -> Optional[io.BytesIO]:
        """
        OPTIMIZED: Downloads audio directly into an in-memory buffer instead of a file.
        """
        try:
            dl_response = self.session.get(
                f"{self.base_url}/dl", headers=self.headers, params={'id': video_id}, timeout=15
            )
            dl_response.raise_for_status()
            data = dl_response.json()
            
            audio_formats = sorted(
                [f for f in data.get('adaptiveFormats', []) if 'audio' in f.get('mimeType', '')] or
                [f for f in data.get('formats', []) if f.get('audioBitrate')],
                key=lambda x: x.get('bitrate', 0),
                reverse=True
            )

            if not audio_formats:
                logger.error(f"No audio formats found for video ID: {video_id}")
                return None

            for stream in audio_formats[:3]:
                url = stream.get('url')
                if not url: continue

                try:
                    logger.info(f"Attempting in-memory download from stream with bitrate {stream.get('bitrate')}")
                    with self.session.get(url, timeout=60, stream=True) as r:
                        r.raise_for_status()
                        
                        audio_buffer = io.BytesIO()
                        total_size = 0
                        for chunk in r.iter_content(chunk_size=1024 * 1024): # 1 MB chunks
                            total_size += len(chunk)
                            if total_size > max_file_size:
                                logger.warning(f"Stream exceeds size limit. Aborting this stream.")
                                audio_buffer.close() # discard buffer
                                break # break from chunk loop
                            audio_buffer.write(chunk)
                        
                        if total_size > max_file_size:
                            continue # continue to next stream

                        logger.info(f"In-memory download successful ({total_size / 1024**2:.2f} MB)")
                        return audio_buffer
                        
                except requests.exceptions.RequestException as e:
                    logger.warning(f"Download from a stream failed: {e}. Trying next.")
                    continue
            
            logger.error(f"All download attempts failed for video ID: {video_id}")
            return None

        except requests.exceptions.RequestException as e:
            logger.error(f"Could not get video details for download: {e}")
            return None

# --- Global API Client ---
RAPIDAPI_KEY = os.getenv('RAPIDAPI_KEY')
if not RAPIDAPI_KEY: raise ValueError("FATAL: RAPIDAPI_KEY environment variable not set.")
api_client = YouTubeMusicAPI(RAPIDAPI_KEY)

# --- Telegram Bot Handlers ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_name = update.effective_user.first_name
    welcome_gif = "https://media0.giphy.com/media/v1.Y2lkPTc5MGI3NjExYWdlNmRxaXZpZG51bnVuMW4ydWlqY2hzNHRjdTFnZnV2c3JmOXE1aSZlcD12MV9pbnRlcm5hbF9naWZfYnlfaWQmY3Q9Zw/78s4AN5lqpg6g2KoXP/giphy.gif"
    welcome_message = (
        f"Hi {user_name}! 🎵\n\n"
        "Welcome to your personal YouTube Music Bot.\n\n"
        "Just send me a <b>song name</b> or a <b>YouTube link</b> to get started!"
    )
    await context.bot.send_animation(
        chat_id=update.effective_chat.id,
        animation=welcome_gif,
        caption=welcome_message,
        parse_mode='HTML'
    )

async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message_text = update.message.text.strip()
    video_id_match = re.search(r'(?:v=|\/)([0-9A-Za-z_-]{11}).*', message_text)
    if video_id_match:
        video_id = video_id_match.group(1)
        status_message = await update.message.reply_text("⏳ Processing URL...", parse_mode='HTML')
        await process_download(status_message, video_id)
        return

    status_message = await update.message.reply_text(f"🔍 Searching for '<b>{message_text}</b>'...", parse_mode='HTML')
    songs = await asyncio.to_thread(api_client.search_songs, message_text)
    
    if not songs:
        await status_message.edit_text("❌ No songs found. Please try a different search term.")
        return

    context.user_data['results'] = songs
    context.user_data['search_type'] = 'search'
    await send_paginated_list(status_message, context, page=0)


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    action, value = query.data.split(':', 1)

    if action == 'play':
        results = context.user_data.get('results', [])
        selection_index = int(value)
        if not results or selection_index >= len(results):
            await query.edit_message_text("❌ Error: Search results expired. Please search again.")
            return
        selected_song = results[selection_index]
        await process_download(query.message, selected_song.video_id, song_title=selected_song.title)

    elif action == 'page':
        await send_paginated_list(query.message, context, page=int(value))
        
    elif action == 'related':
        video_id = value
        await query.message.edit_text("🔗 Searching for related songs...")
        related_songs = await asyncio.to_thread(api_client.get_related_videos, video_id)
        if not related_songs:
            await query.message.edit_text("❌ No related songs found.")
            return
        context.user_data['results'] = related_songs
        context.user_data['search_type'] = 'related'
        await send_paginated_list(query.message, context, page=0)

# --- Helper Functions ---
async def send_paginated_list(message, context: ContextTypes.DEFAULT_TYPE, page: int):
    results = context.user_data.get('results', [])
    search_type = context.user_data.get('search_type', 'search')
    title = "🎵 <b>Search Results</b>" if search_type == 'search' else "🔗 <b>Related Songs</b>"
    
    ITEMS_PER_PAGE = 5
    start_index, end_index = page * ITEMS_PER_PAGE, (page + 1) * ITEMS_PER_PAGE
    
    message_text = f"{title}:\n\n"
    keyboard = []
    for i in range(start_index, min(end_index, len(results))):
        song = results[i]
        display_title = song.title[:50] + ("..." if len(song.title) > 50 else "")
        keyboard.append([InlineKeyboardButton(f"🎧 {display_title}", callback_data=f"play:{i}")])

    nav_buttons = []
    if page > 0: nav_buttons.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"page:{page-1}"))
    if end_index < len(results): nav_buttons.append(InlineKeyboardButton("Next ➡️", callback_data=f"page:{page+1}"))
    if nav_buttons: keyboard.append(nav_buttons)

    await message.edit_text(message_text, parse_mode='HTML', reply_markup=InlineKeyboardMarkup(keyboard))

async def process_download(status_message, video_id: str, song_title: str = "Audio File"):
    try:
        await status_message.edit_text(f"⏳ Downloading '<b>{song_title}</b>'...", parse_mode='HTML')
        
        # OPTIMIZED: Run the in-memory download function in a separate thread
        audio_buffer = await asyncio.to_thread(api_client.download_audio_to_memory, video_id)
        
        if audio_buffer:
            await status_message.edit_text(f"⬆️ Uploading '<b>{song_title}</b>'...", parse_mode='HTML')
            
            # Reset buffer position to the beginning for reading
            audio_buffer.seek(0)
            
            related_button = InlineKeyboardMarkup([[InlineKeyboardButton("🎶 Find Related Songs", callback_data=f"related:{video_id}")]])
            
            await status_message.reply_audio(
                audio=audio_buffer, title=song_title, caption="✅ Here's your track!", reply_markup=related_button
            )
            await status_message.delete()
            audio_buffer.close()
        else:
            await status_message.edit_text("❌ **Download Failed.**\nThe audio might be too large or protected. Please try another song.", parse_mode='Markdown')
    except Exception as e:
        logger.error(f"An error occurred in process_download: {e}")
        await status_message.edit_text("❌ An unexpected error occurred. Please try again.")

# --- Main Bot Execution ---
def main():
    BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
    if not BOT_TOKEN: raise ValueError("FATAL: TELEGRAM_BOT_TOKEN environment variable is required.")
    
    application = Application.builder().token(BOT_TOKEN).build()
    
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))
    application.add_handler(CallbackQueryHandler(button_handler))
    
    logger.info("Bot is starting with polling...")
    application.run_polling()

if __name__ == "__main__":
    main()