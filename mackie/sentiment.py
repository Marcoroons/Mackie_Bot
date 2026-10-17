"""Scores a news article for one stock using Claude, returning structured JSON the news bot can act on."""
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

SYSTEM = """You are an equity news analyst scoring headlines for a short-term (1-3 day) trading bot.
For the given stock and article, judge the likely price impact over the next few trading days.
- sentiment: -1 (very bearish) to 1 (very bullish); 0 if neutral or unrelated to this stock.
- confidence: 0 to 1, how sure you are of the direction.
- materiality: "high" for earnings surprises, guidance changes, M&A, major contracts, regulatory rulings,
  executive departures; "medium" for analyst rating changes, product launches, notable partnerships;
  "low" for opinion pieces, recaps, lists, routine market wrap-ups, or news mainly about another company.
Be conservative: most news is low materiality."""


class NewsScore(BaseModel):
    sentiment: float = Field(ge=-1, le=1)
    confidence: float = Field(ge=0, le=1)
    materiality: Literal["low", "medium", "high"]
    reasoning: str


class SentimentScorer:
    def __init__(self, settings):
        self.client = anthropic.Anthropic(api_key=settings.anthropic_key)
        self.model = settings.claude_model

    def score(self, symbol, article):
        prompt = (
            f"Stock: {symbol}\n"
            f"Headline: {article['headline']}\n"
            f"Summary: {article.get('summary') or '(none)'}\n"
            f"Source: {article.get('source', '')}, published {article['created_at']}"
        )
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=2000,
                system=SYSTEM,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": prompt}],
                output_format=NewsScore,
            )
        except anthropic.APIStatusError as e:
            print(f"Claude error scoring {symbol} news {article['id']}: {e.status_code} {e.message}")
            return None
        except anthropic.APIConnectionError:
            print("Claude unreachable; skipping news scoring this run.")
            return None
        if response.stop_reason == "refusal" or response.parsed_output is None:
            return None
        return response.parsed_output.model_dump()
