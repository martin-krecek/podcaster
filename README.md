# Daily Data Podcast Generator

Small Python project that prepares an English daily briefing plus a matching podcast script covering data & AI news. It runs locally and produces text and optional audio you can distribute further.

## Getting Started

1. **Python environment**
   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **API keys & model**
   - Copy `.env.example` to `.env`.
   - Choose a provider via `MODEL_PROVIDER` (`openai` or `groq`).
   - Provide the matching API key (`OPENAI_API_KEY` or `GROQ_API_KEY`). Adjust `MODEL_NAME` if you prefer a different model (e.g. `llama-3.3-70b-versatile`, `llama3-8b-8192`).
   - Groq exposes Llama 3 / 3.3 family models with a generous free tier. You can find current model IDs at https://console.groq.com/docs.

3. **Sources & specification**
   - The prompt spec lives in `inputs/spec.md` (English output template & rules).
   - Manage RSS/Atom sources via `inputs/feeds.yaml` (`name` + `url`).
   - Optional env vars `NEWS_WINDOW_HOURS` and `NEWS_MAX_ITEMS` tune the time window and number of articles.

4. **Run the script**
   ```bash
   python -m podcaster.main
   ```
   The script prints a structured briefing first, then the podcast monologue. Both are saved into `outputs/daily_briefing_<date>.md` and `outputs/daily_podcast_<date>.md`.
## Text-to-speech options

- **Edge TTS (default)** – Microsoft neural voices, ideal for English. Set `TTS_ENGINE=edge_tts` and pick a voice such as `en-US-JennyNeural` in `.env`.
- **Piper** – offline alternative. Set `TTS_ENGINE=piper` and provide binary/model paths if you prefer local synthesis.

Both engines are listed in `requirements.txt`; see `.env.example` for all variables.

## Publishing via S3 + RSS

- Fill in the S3 and podcast metadata variables in `.env` (`AWS_REGION`, `S3_AUDIO_BUCKET`, `S3_AUDIO_PREFIX`, `S3_FEED_KEY`, `PODCAST_*`).
- Provide AWS credentials via environment variables/credentials files/IAM role so `boto3` can access the bucket.
- The script uploads each generated audio file to `s3://<bucket>/<prefix>/` and updates `S3_FEED_KEY` (default `feed.xml`) with a podcast RSS feed. Ensure objects are publicly readable (bucket policy or `S3_OBJECT_ACL=public-read`).
- Submit the resulting feed URL (e.g. `https://<bucket>.s3.<region>.amazonaws.com/feed.xml`) to Apple Podcasts or other directories. Artwork/title/description come from the `PODCAST_*` variables.

## Next steps

- Tweak `inputs/spec.md` if you want shorter intros, more aggressive tone, additional sections, etc.
- For automation (cron, AWS/Azure Functions) schedule the script as needed.
- Reuse the output files for email, RSS, or other channels—the content is always grounded in real RSS/Atom sources.
