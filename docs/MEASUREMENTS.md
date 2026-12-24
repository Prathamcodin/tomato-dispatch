# Measurements

What was measured, how, and what it showed. The [README](../README.md) has the short version; the raw numbers are in
[`reports/`](../reports). Everything ran on one laptop (i5-13500H, sixteen logical processors, Docker Desktop on Windows)
which was often busy with other things. So the comparisons between two versions, which always ran side by side, say more than
any single number.

- [Which order should the next free rider get?](#which-order-should-the-next-free-rider-get) A test city
- [An ETA that learns](#an-eta-that-learns)
- [What one request costs](#what-one-request-costs)
- [The load test: 300 orders in two minutes](#the-load-test-300-orders-in-two-minutes)
- [The same load again and again](#the-same-load-again-and-again)
- [With a month of orders, in a rush, and with a server killed](#with-a-month-of-orders-in-a-rush-and-with-a-server-killed)
- [More orders than the server can take](#more-orders-than-the-server-can-take)
- [Before and after: what held up new orders](#before-and-after-what-held-up-new-orders)
- [The same comparison after another review](#the-same-comparison-after-another-review)
- [Once more, with the new waiting rule](#once-more-with-the-new-waiting-rule)

## Which order should the next free rider get?

When there are enough riders, the nearest one takes each order and there is nothing to decide. On a busy evening several
orders wait, and every free rider makes somebody happy and somebody else not. A load test says nothing about that: it ends
after two minutes, and the harm of a bad rule adds up over an evening.

So there is a **test city** (`scripts/lab.py`): 60 riders, 30 kitchens, 4 km around the centre, one evening of four and a half
hours, over in a few seconds. The riders and the kitchens are made up. **Who is offered what is decided by the code of the real
server** (`app/dispatch/scoring.py` and `route.py`), and `tests/test_lab.py` asks the real engine on a real database about
the same situations: 60 of 60 random ones got the same answer. 15% of the offers are not answered. Every rule gets exactly the same evenings: the
same orders, the same riders, the same ones who let an offer go.

**Extra wait** is what a customer waits for a finished meal beyond what cannot be helped: from READY to the door, without the
ride itself and the two handovers. Minutes, averages of eight evenings:

| | Calm (203 orders) | Busy (521) | Rush (562) | Heavy rush (794) |
|---|---|---|---|---|
| **Before: 10 s of waiting count as 1 km** | 8.4 | 24.4 | 37.3 | 67.0 |
| **Now: 5 minutes count as 1 km** | 8.4 | **21.1** | **26.4** | **42.1** |
| Always the order that waited longest | 8.4 | 28.0 | 47.2 | 90.8 |
| Always the nearest order | 8.4 | 21.0 | 26.0 | 40.9 |
| Never two orders on one trip | 9.6 | 29.5 | 39.9 | 69.7 |
| Collect for 15 s, then match everybody at once | 8.5 | 20.8 | 25.8 | 41.9 |
| Collect for 60 s, then match everybody at once | 8.9 | 19.9 | 25.5 | 41.5 |

What we learned:

1. **Our first rule was wrong, and it was the one that sounds fair.** After a minute or two the oldest order won from
   anywhere, so riders crossed the city past food that was going cold beside them. They spent the evening riding with empty
   bags (5.0 km for each order instead of 4.1), fewer meals were brought in an hour, and in the end *everybody* waited longer,
   the oldest orders included. In ride hailing this is known as the
   [wild goose chase](https://www.uber.com/blog/research/surge-pricing-solves-the-wild-goose-chase).
2. **Nobody pays for it.** In a rush the slowest 5% went from 82 to 59 minutes, the longest wait from 116 to 93, and the
   edge of town, which a rule about distance might forget, from 39 to 25.
3. **"Always the nearest" is as good on average, and cruel.** In a heavy rush its unluckiest customer waits 195 minutes, ours
   120. That is what the 5 minutes are for.
4. **Two orders on one trip are the biggest help of all,** as [FoodMatch](https://arxiv.org/abs/2008.12905) (a study with data
   from Swiggy) found as well.
5. **Matching everybody at once gains little here:** 1 to 6%, and it costs up to a minute before anybody is asked. It shines
   when many orders *and* many riders wait. We ask a rider within a tenth of a second, so one side never waits.
6. Shorter and longer times than 5 minutes, a wider detour for a second order, a cleverer order of the stops: none of them
   was better without breaking something else. (A better order of the stops gains 3 to 7%, and breaks the promise that the
   customer who ordered first is not made to wait for the second.)

**And in another city?** Eleven different ones, five rush evenings each: small and wide, with 30 riders, with ten kitchens, with
slow and fast traffic, with short and long rides, with riders who answer always or only two times out of three. The average
wait was shorter in every one, by 21 to 41%, and on the worst of the 55 evenings it was the same as before.

![The same rush evening at 21:02: under the old rule 78 meals are waiting for a rider, under the new one 26](images/evening.png)

See one evening twice, side by side: `/evening` on the server. Repeat it: `python scripts/lab.py`, `--cities`. Raw numbers:
[`lab-rules.json`](../reports/lab-rules.json), [`lab-cities.json`](../reports/lab-cities.json).

**What it is not:** a real city. No roads, no traffic lights, no kitchen that is late, no rider who goes home. It is good
for comparing two rules on the same evening, and not for promising anybody 26 minutes.

## An ETA that learns

As long as nobody has the order, nobody can know when it comes: that depends on how many others are waiting. We used to assume
two minutes for finding a rider. On a calm evening that is about right; in a rush it was half an hour too early, which is the
one thing an ETA must not be.

Now the last 30 deliveries around the restaurant say how much time they took on top of the ride, and the middle one of them
counts (`app/tracking/usual.py`). How far the ETA was off on average, before a rider had the order, in minutes:

| | Calm | Busy | Rush | Heavy rush |
|---|---|---|---|---|
| Two minutes, always | 6.4 | 22.6 | 28.8 | 38.7 |
| **What the last deliveries needed** | **4.5** | **10.9** | **14.2** | **19.2** |

After the food was picked up it is within 3 minutes for more than nine looks out of ten, with either. `python scripts/lab.py --eta`,
[`lab-eta.json`](../reports/lab-eta.json).

## What does the customer mean?

Without a Claude key, word rules alone decided what a question to support is about. They had been written with care and tested with
hundreds of sentences. Then we asked them 40 casual questions like "abort", "is the chef done" and "give me my cash back", and they
understood 14. A rule can only know the words that its author thought of.

So a model had to learn it. All of these were trained with the same practice questions, about 2,750, and none of them has seen a
question that it is asked here:

| Understood | 3,603 public questions, English | 60 casual ones, English | 60 casual ones, Hinglish and Hindi |
|---|---|---|---|
| Our word rules | 68% | 27% | 35% |
| **By spelling:** groups of letters, a model that starts from zero | 72% | 78% | 95% |
| **By meaning:** an open language model, only its new top layer trained | 76% | 95% | 78% |
| **By meaning:** the same, all layers trained | 74% | 95% | 88% |
| **Both together**, their chances multiplied | 79% | 97% | 95% |
| **... and the word rules where they are less than 50% sure: this is what runs** | 80% | 97% | 95% |

The two are good at different things. The open model knows English, so it understands "ditch my order", although the word is in none of
the practice questions. It knows no Hindi, and there the one that only looks at letters is better. Together they are better than each alone.

**The public dataset** (Bitext, license CDLA-Sharing-1.0) is a hard test: written by other people, for shops in general, full of typing
mistakes, and 39% of its questions are about things like newsletters, which we have no topic for and should say so. It is
also the only one of the three that nobody here wrote. The casual ones ([`casual.txt`](../training/casual.txt), [`hindi.txt`](../training/hindi.txt)) come
from Claude, like the practice questions, so with real customers it will be fewer. They were written before the last trainings, and no
practice question was added because of them. But they did show that the letters are better at Hindi, and so led to the second reader.

**The 50 questions in [`test.txt`](../training/test.txt)** came when a first model was already trained, so that was a blind test: the
rules understood 72%, the model 78%, and both together 82%. They showed something more important, too. Ten of them asked for things that
had no answer: change the address, call the rider, a rider who was rude, talk to a person. Each has a topic and an honest answer now, and
mostly that answer is "this cannot be done from here". Now it is 50 of 50, but that is no longer blind.

**What we chose by practice questions that were kept back, and not by the tests:** how hard to train the open model (gently was worse, 82
against 85%), whether to go half of the way back to the original afterwards (worse, 83%), and whether to add the chances of both
readers or to multiply them. Hindi costs a little English: a model for English alone had reached 80 and 82% on the public questions.

**What it costs:** about 10 ms of one processor for a question, and 80 MB of memory in every API process. The workers do not load it.
A question that was asked before is not read again, and only one is read at a time, so that a flood of questions cannot take the processors
from dispatch. During a standard load run on two processors (see below) somebody asked support a new question every second: 116
questions, half of them answered within 70 ms and 95% within 115 ms, and the first offers came as quickly as ever (median 37 ms, slowest 198 ms). Side by side with the version before, at the same moment and
twice, the median was 37 and 33 ms with the model, and 36 and 32 ms without.

`python training/check.py --public` measures all of this again. All numbers: [`reports/reader.json`](../reports/reader.json).

## What one request costs

Processor time of all containers together, with 20 clients asking at once and the server allowed two processors:

| | API | PostgreSQL | Redis | Worker | Together |
|---|---|---|---|---|---|
| A rider asks for offers | 1.3 ms | 0.3 | | | **1.6 ms** |
| A location ping | 1.6 | none | 0.3 | | **1.9** |
| A customer reads the order | 2.9 | 0.2 | | | **3.1** |
| Placing an order | 9.3 | 1.8 | 0.4 | | **11.5** |
| Paying for it (webhook) | 10.6 | 2.9 | 0.2 | | **13.7** |
| The food is ready, and a rider is found | 7.2 | 4.4 | 0.7 | 7.8 | **20.2** |

So one processor takes about 500 pings a second: 2,500 riders. And 100 riders who ask for offers every second, ping every five,
and get 300 orders in two minutes need less than half of one.

Claude's library is only loaded when there is a key for it. Without one, that saves 46 MB in every API process (132 → 86) and
two of the three and a half seconds it takes to start.

## The load test: 300 orders in two minutes

`scripts/simulate.py` creates 100 riders who move (time-warped so deliveries finish in a short run), ping,
poll and accept offers (each accept sent twice in parallel; 15% ignored on purpose to exercise the timeout),
pick up and deliver, while orders are placed, paid through signed webhooks and marked ready. Three riders go
silent mid-run. It fails if an order was accepted twice, if a rider ever exceeded capacity, or if **an order was left
waiting while a rider with a free slot was in range**, checked every second. It also fails if the run proves nothing: orders
not created, paid or made ready, placed too slowly, left without a rider, any unexpected error or crash, or results it
could not verify. The report shows the state after exactly 120 s apart from the state after the extra time.

**When a live connection breaks off,** the simulator does what a browser does and opens it again: after half a second, then
later each time, and never all at the same moment. In the end it compares what each customer saw last with how the order
really stands. Somebody who looked at READY while the food was delivered makes the run fail.

`--strict` forgives nothing: every order created and paid before the 120 s are up; 95% of first offers within half a second
and 99% within a second, counting **all orders** and not only those whose first search found a rider; no live connection
broken off, and each one showing a moving rider with an ETA; and a known reason for every order without a rider. The report
also says how busy the simulator itself was, so that a slow test machine is not mistaken for a slow server.

`--expect-interruptions` is for runs in which a server is killed on purpose. Live connections may break off then, and must be
back within 20 s. Nobody knows whether a request that died with the server was done, so it is sent again, as an app does it.
Everything in this API can be sent twice, and the checks show whether anything happened twice.

`python scripts/simulate.py --orders 300 --riders 100 --duration 120 --strict`, **passed** three ways: against everything
a small server runs (`deploy/`: Caddy, the app, Postgres and Redis, sharing two CPUs), against an API with three dedicated
dispatch workers competing for the same jobs (`WORKER_MODE=separate`), and with riders following their live feed instead of
polling (`--listen`). The present version, on 24 December on a laptop (i5-13500H, plugged in, nothing else to do). Raw reports are
in `reports/`.

| Check | Everything on 2 CPUs | API + 3 dedicated workers | Riders listen |
|---|---|---|---|
| Orders created and paid within 120 s / assigned by the end | 300 / 300 | 300 / 300 | 300 / 299 (a rider was still deciding about the last one) |
| **Orders accepted by two riders** | **0** | **0** | **0** |
| **Riders over capacity** (client and server view) | **0** | **0** | **0** |
| **Orders that waited while a free rider was in range** | **0** | **0** | **0** |
| Food ready to first offer, **all orders**: median / 95% / 99% / slowest | 62 / 132 / 196 / 248 ms | 63 / 125 / 174 / 318 ms | 63 / 105 / 186 / 235 ms |
| Only those whose first search found a rider | the same (300 of 300) | 63 / 124 / 173 / 200 ms (299 of 300) | 63 / 105 / 169 / 235 ms (299 of 300) |
| First offers after more than a second / orders that never got one | 0 / 0 | 0 / 0 | 0 / 0 |
| Food ready to rider assigned, median | 0.7 s | 0.6 s | 0.1 s |
| Live connections that broke off / customers who saw something wrong at the end | 0 / 0 | 0 / 0 | 0 / 0 |
| Unexpected errors / requests slower than 1 s | 0 / 0 | 0 / 0 | 0 / 0 |

How fast the laptop is changes from day to day: these three needed 66 / 165, 73 / 158 and 70 / 180 ms (median and 95%) the evening
before. So whether a new version is slower is only ever judged with [both running at the same moment](#once-more-with-the-new-waiting-rule).

The first offer is the server's work, measured with its own stopwatch until the offer is saved. The simulator works it out
again from the public history of each order, where the saving is not counted, and gets 5 to 50 ms less. What the live feed
changes is how soon a rider learns about an offer: polling riders look every 0.75 s, listening riders hear at once, so the
median order is accepted in 0.1 s instead of 0.6 s. The polling endpoint the brief requires is one indexed query and stays
fast under this load. (Live streams are left out of the slow requests: they stay open for minutes by design.) The slowest
5% of "assigned" take 31 s and more in every setup: those are the orders whose first rider ignored the offer on purpose or
had gone silent, 30 s of waiting for an answer, then the next rider.

`--strict` also judges the machine: on a laptop slowing itself down at 20% battery the first setup failed it, with 283 of
the 300 orders created in time. Even then no order had two riders and no rider was over capacity.

Every first offer also records what started its search (`GET /api/ops/dispatch`): 299 or all 300 were found by the search
that began when the food was ready; the other one by a rider freeing up, less than a third of a second later.
When every rider is full, orders wait for one to free up; the check above makes sure that is the only reason.

Killing two of the three workers in the middle of a run (`docker kill`, on 22 December) left 200 of 200 orders assigned, and
no first offer took longer than 0.1 s.

Measured on a laptop with everything, including the simulator, on the same machine.

## The same load again and again

Seven standard loads in a row on the same server (`deploy/`, two processors) and the same database: 2,100 orders in half an hour.
What only shows after a while, such as a connection that is never given back, would show here.

| | First run | Last run |
|---|---|---|
| Food ready to first offer, median / 95% | 55 / 115 ms | 55 / 171 ms |
| Memory of the app (two API processes and the worker), before our own model came, which adds 80 MB to each API process | 295 MB | 299 MB |
| Connections to PostgreSQL / to Redis | 29 / 45 | 29 / 105 |

No error, no warning, no order with two riders, and every order delivered or on its way. The seven medians are between 55 and 57 ms, and 95%
of the first offers came within 115 to 171 ms. The pools of connections fill up to their limit once and stay there. Redis keeps one small entry per order, which disappears after six hours. All containers of the server together use 577 MB.
[`reports/endurance.json`](../reports/endurance.json)

## With a month of orders, in a rush, and with a server killed

`scripts/fill_history.py` filled a database with a month at 50,000 orders a day: 1.5 million orders, 11.5 million timeline
entries, 4.1 GB. The first two `--strict` runs below had that to work on, with an API and three dispatch workers on four
processors, on 23 December (commit `7efe898`). The last one ran on 24 December with the present version, on a fresh database:

| | Standard load | A rush, while a backup is made | A server dies |
|---|---|---|---|
| What happens | 300 orders in 120 s, 100 riders | 600 orders in 120 s, 400 riders. That is 5 a second; if half of a day's 50,000 orders come between 19:00 and 23:00, the city has 2. The hourly backup runs from beginning to end | The standard load on two API servers behind a load balancer. Halfway, one of them and one of the three workers are killed (`docker kill`) |
| Orders created, paid and assigned | 300 of 300 | 600 of 600 | 300 of 300 |
| **Accepted by two riders / riders over capacity / waited while a free rider was in range** | **0 / 0 / 0** | **0 / 0 / 0** | **0 / 0 / 0** |
| Food ready to first offer, all orders: median / 95% / 99% / slowest | 59 / 136 / 228 / 400 ms (median and 95% with an empty database that day: 48 / 113 and 62 / 142) | 216 / 418 / 690 / 1,292 ms | 57 / 127 / 177 / 214 ms |
| Unexpected errors | 0 | 0 | 0. Four requests died with the server. They were sent again, and nothing happened twice. Three live connections broke off, and were back after 0.9 s at the latest |
| Requests slower than 1 s | 0 | 5 | 0 |

With that month in the database, and 50,000 of the orders in the last 24 hours, every admin page answers in 7 to 200 ms
(median); the first look after a restart took up to 3.4 s. The rush found two things that were wrong, and both are fixed:

1. **A backup at full speed held up the whole app.** It keeps one processor busy inside PostgreSQL, and in the rush 1,450
   requests took longer than a second, nearly all in the 73 s of the backup. Hourly backups are made slowly now, and with
   zstd, which needs a fifth of gzip's processor time.
2. **"At most two API processes" was too few for four processors.** Both were full while the other processors had nothing
   to do, and with a backup on top 4 requests failed. There is one per processor now, up to four.

With four full processors this is about what one such server can do. It needs a second one before the city grows further.
Raw reports: `month-*.json` and `app-server-killed.json` in `reports/`. (The rush took two simulators with half of the load
each, because one alone was the slowest part.)

## More orders than the server can take

450 orders in 40 s, about six times that evening, with 250 riders polling and pinging, on two processors for everything:
far too much, on purpose. The same version ran twice at the same time, and the only difference is who gets a database
connection that comes back. Three runs; in the second the two sides swapped processors.

| | The pool's usual queue | First come, first served |
|---|---|---|
| Orders created, of 450 | 419 / 396 / 400 | **450 / 450 / 450** |
| Requests that failed, with a `503` after 10 s in the line | 432 / 704 / 694 | **0 / 0 / 25** |
| Food ready to first offer, median | 356 / 389 / 492 ms | 373 / 551 / 552 ms |
| Accepted by two riders, riders over capacity | 0 | 0 |

In Python's own queue a newcomer can take the connection before the request that waited longest has woken up, and that
one goes to the back of the line: up to 148 connections went past a single request. Now the connection is handed over
(`FirstComeFirstServed` in `app/core/db.py`). The price is that everybody waits: 6,242 answers took longer than a second in
the second run, instead of 2,499. This was a laptop on battery, nearly empty and slower still in the third run, so compare the
columns, not the milliseconds with other tables. Raw numbers: `reports/rush-first-come-first-served.json`.

## Before and after: what held up new orders

An outside review reported first offers after up to half a minute, and blamed the riders who come online: each of them
searched for the same new orders again. To find out, the version before (commit `b9bc6fb`) and this one ran at the same
time under the same load: 100 moving riders pinging every 5 s, 300 orders in 120 s, 15% of the offers ignored on purpose,
two dispatch workers, and for each version a fresh database and two CPUs for everything. PostgreSQL was asked for the
times and for the rules (one rider per order, nobody over capacity, nothing accepted late, everything delivered ...), not
the app. Medians of three runs; the left-behind orders are one run each. All numbers:
[`reports/dispatch-before-after.json`](../reports/dispatch-before-after.json).

| | Before | After |
|---|---|---|
| **Standard load**: food ready to first offer, median / 95% / 99% / longest | 39 / 106 / 177 / 201 ms | 41 / 97 / 168 / 225 ms |
| Searches that led to no offer (about 350 did) | 59 | 2 |
| **The same load, but eight times both workers stand still for 3 s while all 100 riders come online**: orders that had to wait for the workers, counted from when these went on | 1,372 / 1,805 / 2,022 / 2,022 ms | 202 / 552 / 632 / 632 ms |
| All other orders in these runs | 52 / 942 / 1,478 / 1,734 ms | 42 / 116 / 190 / 348 ms |
| Searches that led to no offer | 1,418 | 13 |
| **300 orders that nobody can take**, left behind by earlier tests, then new ones as in the standard load | 177 / 684 / 1,009 / 1,056 ms | 45 / 107 / 134 / 232 ms |
| **600** of them | 20,729 / 38,800 / 41,854 / 43,576 ms | 86 / 253 / 300 / 350 ms |
| **900** of them | 23,245 / 42,569 / 43,622 / 43,934 ms; 31 of the 150 got none in time | 134 / 369 / 824 / 1,056 ms |
| **One moment, the review's own case**: workers stopped, 100 riders come online, 10 orders become ready. First / last offer after the workers go on | 1,260 / 2,203 ms | 263 / 631 ms |
| Searches for these 10 orders | 144 | 10 |
| **Full runs together**: orders delivered; rules broken, of the twelve | 1,800 of 1,800; 0 | 1,800 of 1,800; 0 |

Under the standard load nothing was slow before, and nothing is now. Three things did hold up new orders:

1. **Orders that nobody can take.** Each was searched for again every ten seconds, on the same queue as the new ones.
   With 600 of them the old version could no longer keep up, and new orders waited 20 to 40 s. This is the only way we
   found to get first offers as late as in the review. (How late depends on when it falls behind: an earlier run gave 8 s
   instead of 39 s.) Repeated looks have a slow lane now, where a cheap glance comes first.
2. **Riders who came online searched for orders that had a job of their own.** The review was right about this: whenever
   orders were waiting, a hundred riders started more than a thousand searches, and everybody else's orders waited behind
   those. Riders leave new orders alone now, and have a lane beside the queue.
3. **A worker that stood still lost jobs, and slept for one more second afterwards.** It stops while it waits for the next
   job, Redis hands one over, and the answer is never read. All the extra searches had hidden this. With those gone, the
   lost orders waited 8 s, until the test with the stopped workers found it. Now the worker asks for what it was given.

What remains: when riders are really short, an order needs at least two searches, its own first one and the one that finds
a rider who came free. In a test with 40 orders for 4 riders it was 110 searches (before: up to 160). Looking at orders
nobody can take still costs CPU time: with 900 of them the workers used 2.3 times as much as with 300. If a worker dies
with a job, the order waits about 10 s. And all of this was measured on one laptop.

## The same comparison after another review

The next review, on 23 December, tried commit `7efe898`. In its own case, the last one in the table above, the first offer took
0.5 s and the last one a second: more than it should. So the two versions ran side by side again, in the same way:

| | Before | After |
|---|---|---|
| **Standard load**: food ready to first offer, median / 95% / 99% / longest | 67 / 150 / 217 / 327 ms | 60 / 131 / 218 / 373 ms |
| **The review's own case**, ten rounds each: first / last offer after the workers go on | 241 / 494 ms | 146 / 354 ms |
| The same with workers that had only just been started | 320 / 646 ms | 224 / 578 ms |
| **Eight pauses of 3 s during the load**: orders that had to wait for the workers, two runs each | 357 / 1,095 / 1,191 / 1,191 ms, 526 / 1,026 / 1,765 / 1,765 ms | 510 / 982 / 1,102 / 1,102 ms, 484 / 1,257 / 1,415 / 1,415 ms |
| **600 orders that nobody can take**, then new ones | 139 / 608 / 1,016 / 1,128 ms | 113 / 526 / 1,264 / 1,293 ms |
| Processor time of the workers in that run | 94 s | 71 s |
| **One search**, with 1,000 / 10,000 riders in range | 31 / 432 ms | 12 / 115 ms |
| **The admin's map**, with 1,000 / 10,000 riders | 178 / 1,496 ms | 30 / 272 ms |
| **Full runs together**: orders delivered; rules broken | 900 of 900; 0 | 1,200 of 1,200; 0 |

Two things had held up the workers, and both are gone:

1. **Redis's answers were taken apart in Python, value by value.** With 1,000 riders in range that kept a worker busy for 28 ms
   in every search. Who is near comes as one text now, and that takes 6. Redis needs longer to pack it (6 ms instead of 3) and
   does nothing else meanwhile, so the script asks no question per rider.
2. **Every new database connection stopped to ask PostgreSQL what a `uuid[]` is**: 25 ms, and 115 ms when twelve open at
   once. Ids go as text now. (The first form of that query was as quick in every load run, and took over twelve seconds for
   10,000 riders once PostgreSQL had planned it for an empty table. [Why it looks as it does](DISPATCH.md).)

What did not get better: orders that pile up in a pause wait as long as before, and the runs differ more than the versions do.
Ten and more of them become due at the same moment, on two processors that also run the API, PostgreSQL and Redis. The laptop
was busier than on the day before, so compare the columns with each other and not with the table above: the version of 22
December, run beside today's, now needs 553 / 920 / 1,011 / 1,011 ms where that table says 202 / 552 / 632 / 632, and today's
needs 433 / 776 / 939 / 939. All numbers: [`reports/dispatch-second-comparison.json`](../reports/dispatch-second-comparison.json).

## Once more, with the new waiting rule

On 24 December dispatch changed again: another rule for who gets the next free rider, reasons written down with every offer, closed
worlds for test runs. None of it was meant to be faster, and none of it may make anything slower. The same way of comparing, two
runs of each kind, before (commit `7efe898`) and after, on a laptop with nothing else to do:

| Food ready to first offer, median / 95% / 99% / longest | Before | After |
|---|---|---|
| **Standard load** | 58 / 146 / 226 / 378 ms, 53 / 137 / 205 / 266 ms | 55 / 130 / 191 / 366 ms, 53 / 122 / 154 / 180 ms |
| **Eight pauses of 3 s during the load**: orders that had to wait for the workers | 393 / 711 / 985 / 985 ms, 310 / 856 / 1,398 / 1,398 ms | 307 / 549 / 686 / 686 ms, 277 / 548 / 580 / 580 ms |
| **600 orders that nobody can take**, then new ones | 75 / 211 / 398 / 440 ms, 74 / 188 / 254 / 312 ms | 66 / 169 / 198 / 301 ms, 65 / 175 / 384 / 397 ms |
| Processor time of the workers: standard load / with the 600 orders | 41 and 41 s / 73 and 72 s | 46 and 44 s / 53 and 54 s |
| **Orders delivered; rules broken** | 1,200 of 1,200; 0 | 1,200 of 1,200; 0 |

So it is not slower. The reasons cost the workers a little time in the standard load, and left-over orders cost less than before.

In a flood it is, a little: 150 orders placed, paid and ready at the same moment, on two processors for everything. Of all these requests
322 and 265 took longer than a second in two runs, and 278 and 222 before. An order that becomes ready now asks Redis first what is usual
around there, and in a flood every question means standing in line once more.

All numbers: [`reports/dispatch-third-comparison.json`](../reports/dispatch-third-comparison.json).
