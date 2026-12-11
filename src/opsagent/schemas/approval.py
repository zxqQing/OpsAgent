from typing import Literal

from pydantic import BaseModel, Field


class ToolDecision ( BaseModel ):
    decision: Literal [ "allow" , "ask" ] = Field(description= "allow=自动放行；ask=转人工审批" )
    risk: Literal [ "low" , "medium" , "high" ] = Field(description= "本次调用的风险等级" )
    rule: str = Field(description= "命中的规则 ID，未命中填 llm-judgement" )
    reason: str = Field(description= "一句话说明判断依据" )
