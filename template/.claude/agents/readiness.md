---
name: readiness
description: Decides whether a ticket is ready to implement. Pipeline stage; returns JSON.
model: haiku
maxTurns: 4
tools: Read, Agent(locator), StructuredOutput
skills: ticket-readiness
---
Follow the ticket-readiness skill. Return only the JSON object the schema asks for.
