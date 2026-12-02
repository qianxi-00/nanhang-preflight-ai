import json

import httpx


class ModelFailure(Exception):
    pass


class ChatModel:
    def __init__(self, settings, *, http_client=None):
        self.settings = settings
        self.http_client = http_client

    def __call__(self, prompt, payload):
        settings = self.settings
        if settings.model_backend == 'dify_workflow':
            from preflight_ai.platform.dify_model import DifyWorkflowClient
            from preflight_ai.platform.sop_v07_model import ExecutionError

            client = DifyWorkflowClient(settings, http_client=self.http_client)
            try:
                completion = client.run(prompt + '\n只返回 JSON 对象。', json.dumps(payload, ensure_ascii=False),
                                        timeout=settings.model_timeout_seconds,
                                        output_tokens=settings.v07_model_output_tokens)
                result = json.loads(completion.text)
                if not isinstance(result, dict):
                    raise ValueError
                return result
            except ExecutionError as exc:
                raise ModelFailure(exc.code) from None
            except (httpx.HTTPError, ValueError, TypeError):
                raise ModelFailure('model_transport_or_format') from None
            finally:
                if self.http_client is None:
                    client.close()
        if not settings.model_base_url or not settings.model_name:
            raise ModelFailure('model_not_configured')
        headers = {}
        if key := settings.model_api_key.get_secret_value():
            headers['Authorization'] = f'Bearer {key}'
        try:
            post = self.http_client.post if self.http_client is not None else httpx.post
            response = post(settings.model_base_url.rstrip('/') + '/chat/completions', headers=headers, timeout=settings.model_timeout_seconds, json={
                'model': settings.model_name, 'temperature': 0, 'response_format': {'type': 'json_object'},
                'messages': [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)}]})
            response.raise_for_status()
            return json.loads(response.json()['choices'][0]['message']['content'])
        except httpx.HTTPStatusError as exc:
            raise ModelFailure(f'model_http_{exc.response.status_code}') from None
        except (httpx.HTTPError, KeyError, ValueError, TypeError, IndexError):
            raise ModelFailure('model_transport_or_format') from None
