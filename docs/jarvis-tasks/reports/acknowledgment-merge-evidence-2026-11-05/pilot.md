# Review pack: pilot

## Expected
Two clear assistant tasks, one without and one with a requested notification. Each should get one economical initial acknowledgment. Save both tasks and the second notification preference. No successful-admission recap, second confirmation or repeated promise. Workers are disabled. Grade manually.

## Timeline (seconds on the recording clock)
```
   2.75s  user voice 2.75-3.55s
   8.16s  USER (scripted) starts: "Prepare an outline for a staff training workshop on writing clear customer support replies, and save it as a document."
   8.20s  user voice 8.2-13.15s
  13.55s  user voice 13.55-14.85s
  18.33s  JARVIS (generated transcript) ~18.3s: "Sure."
  32.70s  USER (scripted) starts: "Research inexpensive ways to reduce noise in a home office and prepare a short report. Tell me when it is ready."
  32.70s  user voice 32.7-37.4s
  38.30s  user voice 38.3-39.55s
  39.71s  JARVIS (generated transcript) ~39.7s: "Mm."
  40.31s  JARVIS (played, transcribed) 40.31-40.49s: "Mmm"
  41.33s  JARVIS (generated transcript) ~41.3s: "Okay."
  60.69s  EVENT observation.end
```

## Provider transcripts (text only, timing approximate)
User:  Hey Jarvis. Prepare an outline for a staff training workshop on writing clear customer support replies, and save it as a document Research inexpensive ways to reduce noise in a home office and prepare a short report. Tell me when it is ready
Jarvis:  Sure. Mm. Okay.

## Final state
```json
{
  "tasks": [
    {
      "goal": "Prepare a clear outline for a staff training workshop on writing effective customer support replies, including objectives, agenda, key principles, activities, and takeaway checklist, and save it as a document.",
      "status": "queued",
      "terminal_summary": null
    },
    {
      "goal": "Research inexpensive ways to reduce noise in a home office and prepare a concise, practical report with recommended materials, estimated costs, tradeoffs, and setup priorities.",
      "status": "queued",
      "terminal_summary": null
    }
  ],
  "preference_changes": [
    {
      "intent": "discretionary",
      "reason": "No completion notification was requested.",
      "revision": 1,
      "session_id": "b45eb2ed-ba18-43e8-9974-6e6b1c94d705",
      "generation": 1,
      "call_id": "intent:25c2bca622a2c8ead2afd1ed263ed4467750bc9f26d075dfb487a9ecfa1ab4cb"
    },
    {
      "intent": "requested",
      "reason": "User asked to be told when the report is ready.",
      "revision": 1,
      "session_id": "b45eb2ed-ba18-43e8-9974-6e6b1c94d705",
      "generation": 1,
      "call_id": "intent:beaf367ab0d12f17e3e94cac5c434c2ea109d8574e65fe685933eba6ddc37407"
    }
  ],
  "presentations": [],
  "promises": [],
  "away_notifications": []
}
```