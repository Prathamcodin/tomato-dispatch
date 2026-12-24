# Teaching our own small model

What it is for, and how well it does: [Our own small model](../README.md#our-own-small-model). The server does not need this folder,
only its result, `app/support/reader.npz`.

| File | |
|---|---|
| `practice.txt`, `practice-hindi.txt` | The practice questions, topic by topic, in English and in Hindi and Hinglish. Written with the help of Claude |
| `test.txt` | 50 typical questions, put together by Pratham. Never practised |
| `casual.txt`, `hindi.txt` | 60 each, the way people type when they are hungry. Never practised |
| `declined.txt` | 294 sentences with a "not" in them: "don't cancel it", and "why was it not cancelled?". They test the rules in `app/support/declined.py`, which come before the model |
| `train.py` | Trains the model, rounds its numbers and writes `reader.npz` |
| `check.py` | Asks it all test questions, and with `--public` some thousand from a public dataset |
| `original.json` | What the original library makes of the test questions. `tests/test_reader.py` compares the server's own code with it |

**To teach it something new:** add some twenty questions to a topic, or a new topic with fifty. A new topic also needs an answer, in
`_about` in `app/support/fallback.py`. Then:

```bash
pip install torch transformers         # only here, not on the server
python training/train.py               # about ten minutes without a graphics card
python training/check.py --public      # is it better than before?
pytest -q tests/test_reader.py tests/test_support.py tests/test_support_matrix.py tests/test_support_hindi.py tests/test_declined.py
```

A question that is in a test file is left out of the training, also if somebody adds it to the practice questions by accident.
