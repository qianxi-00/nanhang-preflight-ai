import json

import httpx


class ModelFailure(Exception):
    pass


class ChatModel:
    def __init__(self, settings):
        self.settings = settings

    def __call__(self, prompt, payload):
        settings = self.settings
        if not settings.model_base_url or not settings.model_name:
            raise ModelFailure('model_not_configured')
        headers = {}
        if key := settings.model_api_key.get_secret_value():
            headers['Authorization'] = f'Bearer {key}'
        try:
            response = httpx.post(settings.model_base_url.rstrip('/') + '/chat/completions', headers=headers, timeout=settings.model_timeout_seconds, json={
                'model': settings.model_name, 'temperature': 0, 'response_format': {'type': 'json_object'},
                'messages': [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]})
            response.raise_for_status()
            return json.loads(response.json()['choices'][0]['message']['content'])
        except httpx.HTTPStatusError as exc:
            raise ModelFailure(f'model_http_{exc.response.status_code}') from None
        except (httpx.HTTPError, KeyError, ValueError, TypeError, IndexError):
            raise ModelFailure('model_transport_or_format') from None
