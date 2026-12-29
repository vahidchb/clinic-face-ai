"""DeepEval judge for clinic after-photo realism (deepeval 4.x API).

What is being tested
--------------------
One test case = one patient. DeepEval's GEval metric sends everything
below to a vision LLM judge, which scores 0..1 how close the app's
after photo is to the real after photo, zone by zone.

Where each piece is defined (the LLMTestCase in main()):
  input           = system prompt + BEFORE photo + reference examples
                    (exactly what the app gave the image model)
  actual_output   = the app-generated AFTER photo   <- what we grade
  expected_output = the REAL after photo of the same patient (ground truth)

Files live in eval/multi4/ (gitignored: real patient photos) and
examples/ (reference pairs). To grade a new case, replace those files.

Run (judge = vision model on the Hormouz gateway, same key as app .env):
    pip install deepeval
    python scripts/deepeval_after_eval.py
"""
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
CASE = os.path.join(ROOT, "eval", "multi4")
EXAMPLES = os.path.join(ROOT, "examples")


def load_env():
    """Read KEY=VALUE lines from the project .env (no extra dependency)."""
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"'))


def main():
    load_env()
    api_key = os.getenv("AI_GATEWAY_API_KEY")
    if not api_key:
        sys.exit("AI_GATEWAY_API_KEY not found (put it in .env like the app).")

    from deepeval.metrics import GEval
    from deepeval.models import OpenAIModel
    from deepeval.test_case import LLMTestCase, MLLMImage, SingleTurnParams

    def img(path):
        # MLLMImage stringifies to a slug deepeval swaps for the real
        # image when it builds the judge prompt.
        return str(MLLMImage(url=os.path.abspath(path), local=True))

    with open(os.path.join(CASE, "system_prompt.txt"), encoding="utf-8") as f:
        system_prompt = f.read()

    test_case = LLMTestCase(
        input=(
            "System prompt given to the image model:\n" + system_prompt
            + "\nBEFORE photo of the patient: "
            + img(os.path.join(CASE, "before.jpg"))
            + "\nReference example pairs (other patients): lip "
            + img(os.path.join(EXAMPLES, "lip_real05_before.jpg"))
            + img(os.path.join(EXAMPLES, "lip_real05_after.jpg"))
            + " cheek "
            + img(os.path.join(EXAMPLES, "cheek-filler_real_before.jpg"))
            + img(os.path.join(EXAMPLES, "cheek-filler_real_after.jpg"))
        ),
        actual_output=(
            "App-generated AFTER photo: "
            + img(os.path.join(CASE, "app_after.jpg"))
        ),
        expected_output=(
            "REAL after photo of the same patient after lip filler, cheek "
            "filler, chin filler and jawline filler (clothing/makeup "
            "differ; ignore that): "
            + img(os.path.join(CASE, "real_after.jpg"))
        ),
    )

    class GatewayJudge(OpenAIModel):
        # DeepEval only whitelists OpenAI model names for multimodal;
        # our judge is Gemini behind the Hormouz gateway, which does
        # accept images, so declare that explicitly.
        def supports_multimodal(self):
            return True

    judge = GatewayJudge(
        model=os.getenv("AI_VISION_MODEL", "google/gemini-3.1-flash-lite"),
        base_url=os.getenv("AI_GATEWAY_BASE_URL", "https://api.hormouz.net/v1"),
        api_key=api_key,
    )
    metric = GEval(
        name="After-photo realism vs real result",
        criteria=(
            "Score how close the app-generated AFTER photo (actual_output) "
            "is to the REAL after photo (expected_output), zone by zone: "
            "lip fullness, cheek fullness/lift, chin projection, jawline "
            "definition. Penalize any change the prompt forbade: "
            "noticeable skin texture smoothing or tone change (slightly "
            "enhanced makeup is allowed), identity drift, "
            "background/clothing/lighting change. Ignore clothing, "
            "headscarf and lipstick differences in the real photo. "
            "1 = each treated zone changed by the same amount as reality "
            "and nothing else changed; 0 = unrelated to reality."
        ),
        evaluation_params=[
            SingleTurnParams.INPUT,
            SingleTurnParams.ACTUAL_OUTPUT,
            SingleTurnParams.EXPECTED_OUTPUT,
        ],
        threshold=0.7,
        model=judge,
        async_mode=False,
    )

    # Direct measure(), not deepeval.evaluate(): evaluate() writes a
    # test-run cache that crashes on Windows without portalocker[win32]
    # (cached_test_run is None) AFTER the paid judge call returns.
    metric.measure(test_case)
    print("Score:", metric.score)
    print("Reason:", metric.reason)


if __name__ == "__main__":
    main()
