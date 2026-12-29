"""DeepEval judge for clinic after-photo realism.

Compares: before photo + system prompt + reference examples (input),
app-generated after photo (actual), real clinic after photo (expected).

DeepEval is a framework, not an upload site: the judge is a vision LLM.
Point it at the Hormouz gateway (OpenAI-compatible) via env vars:

    pip install deepeval
    set AI_GATEWAY_API_KEY=...        (same key as the app .env)
    python scripts/deepeval_after_eval.py

Optional: AI_GATEWAY_BASE_URL, AI_VISION_MODEL (defaults match app.py).
"""
import os
import sys

BASE = os.path.join(os.path.dirname(__file__), "..", "eval", "multi4")
EXAMPLES = os.path.join(os.path.dirname(__file__), "..", "examples")

os.environ.setdefault("OPENAI_BASE_URL",
                      os.getenv("AI_GATEWAY_BASE_URL", "https://api.hormouz.net/v1"))
if os.getenv("AI_GATEWAY_API_KEY"):
    os.environ.setdefault("OPENAI_API_KEY", os.environ["AI_GATEWAY_API_KEY"])
JUDGE_MODEL = os.getenv("AI_VISION_MODEL", "google/gemini-3.1-flash-lite")

from deepeval import evaluate
from deepeval.metrics import MultimodalGEval
from deepeval.test_case import MLLMImage, MLLMTestCase, MLLMTestCaseParams


def img(path):
    return MLLMImage(url=os.path.abspath(path), local=True)


with open(os.path.join(BASE, "system_prompt.txt"), encoding="utf-8") as f:
    system_prompt = f.read()

test_case = MLLMTestCase(
    input=[
        "System prompt given to the image model:\n" + system_prompt,
        "BEFORE photo of the patient:",
        img(os.path.join(BASE, "before.jpg")),
        "Reference example pairs (other patients, lip/cheek/chin/jawline):",
        img(os.path.join(EXAMPLES, "lip_real05_before.jpg")),
        img(os.path.join(EXAMPLES, "lip_real05_after.jpg")),
        img(os.path.join(EXAMPLES, "cheek-filler_real_before.jpg")),
        img(os.path.join(EXAMPLES, "cheek-filler_real_after.jpg")),
    ],
    actual_output=[
        "App-generated AFTER photo:",
        img(os.path.join(BASE, "app_after.jpg")),
    ],
    expected_output=[
        "REAL after photo of the same patient after lip filler, cheek "
        "filler, chin filler and jawline filler (clothing/makeup differ; "
        "ignore that):",
        img(os.path.join(BASE, "real_after.jpg")),
    ],
)

criteria = (
    "Score how close the app-generated AFTER photo is to the REAL after "
    "photo, zone by zone: lip fullness, cheek fullness/lift, chin "
    "projection, jawline definition. Penalize any change the prompt "
    "forbade: noticeable skin texture smoothing or tone change "
    "(slightly enhanced makeup is allowed), identity "
    "drift, background/clothing/lighting change. Ignore clothing, "
    "headscarf and lipstick differences in the real photo. A score of 1 "
    "means each treated zone changed by the same amount as reality and "
    "nothing else changed; 0 means the changes are unrelated to reality."
)

metric = MultimodalGEval(
    name="After-photo realism vs real result",
    criteria=criteria,
    evaluation_params=[
        MLLMTestCaseParams.INPUT,
        MLLMTestCaseParams.ACTUAL_OUTPUT,
        MLLMTestCaseParams.EXPECTED_OUTPUT,
    ],
    threshold=0.7,
    model=JUDGE_MODEL,
)

if __name__ == "__main__":
    if not os.getenv("OPENAI_API_KEY"):
        sys.exit("AI_GATEWAY_API_KEY is not set — the judge model needs it.")
    evaluate(test_cases=[test_case], metrics=[metric])
    print("Score:", metric.score)
    print("Reason:", metric.reason)
