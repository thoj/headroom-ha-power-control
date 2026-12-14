# Real-charger probe (level 5)

`probe.py` runs the charger probes from [the test plan](../../docs/Testing.md#level-5-real-charger)
against a real Home Assistant through its REST API. Each probe answers one open question
in the requirements. It is written in step 0 and is not ready yet.

Safety rules for every run on a real home:

- A person is present and the car is plugged in.
- The script uses only the dynamic limits and the phase mode. It never touches the two
  maximum limits.
- The script puts every setting back as it found it, also when a probe fails.
