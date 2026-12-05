import os
from functools import lru_cache

from langchain_openai import ChatOpenAI

from utils.env_utils import load_env

load_env()

# 创建大模型实例
@lru_cache(maxsize=1)
def get_llm_agent():
     return  ChatOpenAI(
         model=os.environ['ALIYUN_MODEL'],
         api_key=os.environ['ALIYUN_API_KEY'],
         base_url=os.environ['ALIYUN_BASE_URL']
     )
            