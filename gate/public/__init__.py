"""What a public deployment adds around the gate. Off unless its variables are set.

``gate.public.app`` wraps the unchanged application of ``gate.app``: it decides who may
call what, and adds sandbox sessions, the demo, the LLM budget and JSON logs. No
decision of the gate depends on this package.
"""
