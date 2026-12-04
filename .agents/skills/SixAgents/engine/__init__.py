"""SixAgents RSI 引擎。L3 工具层：控制流、评分、门禁都在这里，只依赖标准库。

主会话（Operator）跑 cli.py，编排器返回 TaskSpec；Operator 把 TaskSpec 派给子代理，
子代理把文件写到 TaskSpec 指定的位置，Operator 再把回执交回编排器。
编排器不调模型，不启动 agent。
"""
