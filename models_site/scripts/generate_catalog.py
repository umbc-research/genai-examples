import json
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from urllib.parse import urlencode


def number_or_none(value):
    if value is None or value == "" or isinstance(value, bool):
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    if not math.isfinite(number) or number < 0:
        return None

    return number


def normalize_model(item):
    info = item.get("model_info") or {}
    params = item.get("litellm_params") or {}

    if not isinstance(info, dict):
        info = {}

    if not isinstance(params, dict):
        params = {}

    provider = info.get("litellm_provider")
    if not isinstance(provider, str) or not provider:
        model = params.get("model")
        if isinstance(model, str) and "/" in model:
            provider = model.split("/", 1)[0]
        else:
            provider = "Other"

    name = item.get("model_name")
    if not isinstance(name, str) or not name:
        name = "Unnamed model"

    context = info.get("max_input_tokens")
    if context is None:
        context = info.get("max_tokens")

    tools = info.get("supports_function_calling")
    if not isinstance(tools, bool):
        tools = None

    return {
        "name": name,
        "provider": provider,
        "context": number_or_none(context),
        "maxOutput": number_or_none(info.get("max_output_tokens")),
        "inputCost": number_or_none(info.get("input_cost_per_token")),
        "outputCost": number_or_none(info.get("output_cost_per_token")),
        "tools": tools,
    }


def main():
    base_url = os.environ.get("LITELLM_BASE_URL", "").rstrip("/")
    api_key = os.environ.get("LITELLM_API_KEY", "")

    if not base_url or not api_key:
        print("Missing LITELLM_BASE_URL or LITELLM_API_KEY.", file=sys.stderr)
        sys.exit(1)

    all_items = []
    page = 1
    total_pages = 1

    while page <= total_pages:
        query = urlencode({"page": page, "size": 50})
        request = Request(
            f"{base_url}/v2/model/info?{query}",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )

        try:
            with urlopen(request, timeout=30) as response:
                data = json.load(response)
        except HTTPError as error:
            print(f"LiteLLM request failed with HTTP {error.code}.", file=sys.stderr)
            sys.exit(1)
        except (URLError, TimeoutError, json.JSONDecodeError):
            print("Could not retrieve or parse the LiteLLM catalog.", file=sys.stderr)
            sys.exit(1)

        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            print("Unexpected LiteLLM response format.", file=sys.stderr)
            sys.exit(1)

        # Verify the endpoint accepted the requested page number.
        if data.get("current_page") != page:
            print(
                f"Expected page {page}, got {data.get('current_page')}. "
                "Check LiteLLM's pagination parameter names.",
                file=sys.stderr,
            )
            sys.exit(1)

        all_items.extend(items)
        total_pages = data.get("total_pages", 1)
        page += 1

    if not all_items:
        print("LiteLLM returned an empty model catalog; refusing to publish.", file=sys.stderr)
        sys.exit(1)

    catalog = {
        "models": [normalize_model(item) for item in all_items],
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }

    output = Path(__file__).resolve().parents[1] / "public" / "models.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")

    print(f"Generated catalog with {len(catalog['models'])} models.")


if __name__ == "__main__":
    main()
