import json
from mcp.server import MCPServer
from youtube_transcript_api import YouTubeTranscriptApi
import yt_dlp

mcp = MCPServer("youtube")
ytt_api = YouTubeTranscriptApi()

@mcp.tool()
def get_transcript(video_id: str, languages: list[str] | None = None) -> str:
    """Fetch the transcript for a YouTube video ID (not the full URL)."""
    langs = languages or ["en"]
    fetched = ytt_api.fetch(video_id, languages=langs)
    return "\n".join(snippet.text for snippet in fetched)

@mcp.tool()
def get_video_info(url: str) -> str:
    """Fetch metadata (title, channel, duration, description, chapters) for a video URL."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
        summary = {
            "title": info.get("title"),
            "channel": info.get("channel"),
            "upload_date": info.get("upload_date"),
            "duration_seconds": info.get("duration"),
            "view_count": info.get("view_count"),
            "description": info.get("description"),
            "chapters": info.get("chapters"),
        }
        return json.dumps(summary, indent=2)

if __name__ == "__main__":
    mcp.run()
