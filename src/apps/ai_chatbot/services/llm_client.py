import logging
from django.conf import settings
# Import the schemas from your tools file
from apps.ai_chatbot.services.tools import build_tool_schemas, TOOL_SCHEMAS

logger = logging.getLogger(__name__)

class LLMClient:
    def __init__(self):
        self.provider = settings.AI_PROVIDER
        if self.provider == 'groq':
            from groq import Groq
            self.client = Groq(api_key=settings.GROQ_API_KEY)
            self.model = settings.GROQ_MODEL
        elif self.provider == 'openai':
            from openai import OpenAI
            self.client = OpenAI(api_key=settings.OPENAI_API_KEY)
            self.model = settings.OPENAI_MODEL
        else:
            raise ValueError(f"Unsupported AI_PROVIDER: {self.provider}")

    def chat(self, messages, tools=None, temperature=0.4):
        # If tools is None or empty, we should still include get_system_url
        # because the system prompt explicitly commands the AI to use it.
        final_tools = tools or []
        
        # Check if get_system_url is already in the list to avoid duplicates
        tool_names = [t.get('function', {}).get('name') for t in final_tools]
        if 'get_system_url' not in tool_names:
            # Append the schema for get_system_url
            final_tools.append(TOOL_SCHEMAS['get_system_url'])

        kwargs = dict(
            model=self.model,
            messages=messages,
            temperature=temperature,
        )
        if final_tools:
            kwargs['tools'] = final_tools
            kwargs['tool_choice'] = 'auto'

        try:
            resp = self.client.chat.completions.create(**kwargs)
        except Exception:
            logger.exception("LLM call failed")
            return {'content': "Sorry, I hit a snag. Please try again.",
                    'tool_calls': [], 'tokens': 0}

        choice = resp.choices[0].message
        return {
            'content': choice.content or '',
            'tool_calls': getattr(choice, 'tool_calls', []) or [],
            'tokens': resp.usage.total_tokens if resp.usage else 0,
        }