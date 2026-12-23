# Flight synchronization review

The archive supports keeping one linear clock per power-on. Fit both ends of
that clock together, then verify the timing across the recording.

## Power loss during a recording

Read the armings in flash order before sorting anything by time. A new log
that starts at or before the previous log ends begins a candidate power cycle.
A long interval with increasing timestamps stays on the same clock. A reset
that leaves no reversal in the timestamps cannot be identified this way.

For multiple cycles, one file must contain all unique logs in order, and all
logs must identify the same drone. Individual exports can duplicate parts of
that file. Conflicting orders stop processing. Separate files with no complete
dump can still supply an ordinary flight with non-overlapping logs.

Search the **full video** for each cycle with the usual thresholds. A match
must survive comparison with other possible positions, including positions
already used by another cycle. Each arming must intersect the recording and
the estimated power-on of each subsequent cycle must follow the end of the
previous cycle. If any check fails, stop before rendering. For accepted cycles,
convert sample times to video seconds for both telemetry and chapters. Keep
gaps empty. The method assumes continuous DVR timing within each cycle.

The 510 s recording from December 20 had 14 armings. The controller clock
went from 272.216 s to 13.283 s between armings 5 and 6. The estimated second
power-on was 263.41 s into the video, after the previous disarm at 262.62 s.

| Cycle | Armings | First to last sample in video (s) | Drift (ms/s) | Matching windows | Max absolute residual |
| --- | ---: | --- | ---: | ---: | ---: |
| 1 | 5 | 2.34–262.62 | +1.73 | 10/10 | 18 ms |
| 2 | 9 | 276.67–507.84 | +1.83 | 14/14 | 30 ms |

These residuals measure local agreement with the fitted clocks. They do
not identify the electrical cause of the restart or prove that every short
arming has enough motion for an independent match.

As a separate check on this recording, scoring each whole arming over
the same ±1 s shift grid gave a maximum absolute correction of 22 ms
across the 14 armings. Neither cycle matched the previous recording
(peak ratios 1.04 and 1.01). The previous logs also failed against this
video (1.05). The threshold remained 1.30.

## What changed

1. **Frame timing.** Use the first recorded frame as time zero for the overlay,
   chapters and start offset. Preserve the gaps from missing DVR packets. Count
   a frame pair only when its duration and all three motion estimates are usable.
2. **Global search.** Keep the masked FFT correlation across offsets and drift
   rates. Compare competing clocks at the first usable pair so a nonzero timestamp
   origin cannot turn a nearby drift rate into a distant rival. Discount a rival
   that has less overlap than the winner by the square root of the overlap ratio,
   because chance correlation grows as the overlap shrinks. The peak ratio
   screens for ambiguity. It cannot establish a match on its own.
3. **Refinement.** The previous solver adjusted the midpoint offset and drift in
   turn. If motion is concentrated near one end, both adjustments can disturb the
   same strong signal. The new solver searches a 5 by 5 grid of corrections at the
   two ends of the overlap. It moves the grid to the best point, with a limit of
   six passes per scale, and reduces the spacing from 20 ms to 0.5 ms. Each trial
   still scores the gyro integral over the actual frame intervals. A short clip can
   give a poor initial drift, so the search limits the final drift to ±6 ms/s and
   permits it to move several coarse steps from its starting value. The grid spacing
   sets the search resolution. Actual accuracy depends on the motion in the recording.
4. **Verification.** Slide 10 s windows within each arming. Shift the fitted clock
   by up to 300 ms in either direction, keeping its drift. This avoids attributing
   within-window drift to a timing error. Score all shifts of a window together.
   When no local peak qualifies, look for a conflicting peak out to ±1 s in
   10 ms steps. Those extra peaks can only count against the alignment. The
   windows check the result and never refit it.
5. **Smooth motion.** A broad peak can raise the local median enough to fail
   the sharpness test. If exactly two windows qualify, both must agree with the
   clock, be disjoint and span at least half the overlap before the verifier
   considers more evidence. For each remaining window, compare its strongest
   peak with the median score sampled every 10 ms across ±1 s. This reuses the
   scores from step 4 and keeps the same score and sharpness thresholds.
   A distant winner counts against the clock. In the combined set, the first
   and last qualifying windows must agree, as must at least three disjoint
   windows. All the usual residual checks still apply.

Earlier fixes correctly allowed isolated windows to disagree. The old 80% rule
also allowed a sustained timing change near the end. The render now stops when
three consecutive usable windows each miss the model by more than 50 ms and
their residuals have a standard deviation of 20 ms or less. The agreeing windows must
also span at least half the video/log overlap. This limits how far a short cluster
of good measurements can be extrapolated. It does not require continuous motion
or telemetry through the disarmed gaps.

## Short overlaps at the edge of the logs

The 350 s recording from December 19 was rejected with a peak ratio of 1.23.
The best clock aligned 7689 motion pairs and 18 of its 19 windows agreed within
18 ms. The rival aligned only about 790 pairs at the edge of the logs and had no
usable window. The overlap discount removes this kind of rival. A rival with as
much overlap as the winner still counts in full.

## Smooth motion after re-arming

In the 216 s recording from December 16, the first arming lasted 5.4 s,
below the 6 s minimum for a partial window. Only two windows in the next
arming passed the local sharpness test. Both still agreed after inserting
a 150 ms timing jump halfway through the recording. Accepting two windows
alone would have missed that jump.

The wider comparison verified 25 windows on the original recording, including
15 disjoint windows. The maximum absolute residual was 32 ms. A smooth flight
with fewer than two sharp windows still fails verification.

The replay matched all 15 recordings and rejected all 210 mismatched pairs.
On the December 16 flight, all 24 injected jumps failed verification (75, 150,
300, 600, 900 and 1200 ms at 50%, 75%, 85% and 90% of the video). Removing a
random 25% of motion pairs kept the match in all five trials.

## Earlier replay results

Baseline `f0217ef` and the revised solver were compared on the same extracted
motion and gyro arrays from 13 sessions, 189 logs and about 95 minutes of video.

| Check | Baseline | Revised |
| --- | ---: | ---: |
| Previously accepted sessions | 12/12 | 12/12 |
| Pending 7 min 41 s session | Rejected | Accepted |
| Wrong video/log pairs rejected | 156/156 | 156/156 |
| Pending session drift | +1.96 ms/s | +1.81 ms/s |
| Pending session mean residual | −20 ms | −0.4 ms |
| Pending session residual standard deviation | 19 ms | 10.6 ms |

The pending session had 29 qualifying windows after the change, with a maximum
absolute residual of 26 ms. Its fitted clock moved by +15 ms at the beginning
and −55 ms at the end. The largest change at either endpoint on the other
12 sessions was 11 ms. Ten wrong pairs passed the global search and failed
verification. The strongest wrong peak ratio was 1.59, above the weakest genuine
ratio of 1.55. Raising one threshold would not separate these cases.

In five sessions, randomly discarding another 25% of motion pairs kept all
five matches. Inserting a 150 ms timestamp jump at 50% or 85% of each session
caused all ten modified recordings to fail verification. Keeping motion only
in the first 50 s also caused all five to fail. In one such trial the short
cluster alone would have moved the end of the clock by 123 ms.

An adversarial review also tested a 22 s synthetic clip with strong early motion.
Limiting the drift correction to 1 ms/s left the end 23 ms off. Limiting the
absolute drift instead brought that error below 1 ms. In a separate 160 s test,
a 600 ms timing jump made later windows disappear from the local search. The
wider check rejected the jump both 90 s and 135 s into the recording.

Real recordings have no independently measured clock. Residuals describe
agreement between two signals, and overlapping windows share frames. Synthetic
tests with known clocks check accuracy separately. The span rule is conservative
and can reject a genuine session with little visible motion. Timing jumps beyond
the 1 s search range or outside usable windows can still go undetected. The
renderer assumes DVR AVI timing with the video starting at the beginning of the
recording. Containers with a delayed video stream were outside this review.

## Repeat the checks

Run the following from the repository root with FFmpeg and ffprobe on PATH.

```sh
uv run pytest -q tests/test_flight_sync.py
uv run python scripts/check_sync.py done videos --mismatches
```

Give the script directories containing flight folders. Each folder should be
a distinct recording with its own logs. The script skips standalone videos.
It keeps motion arrays in memory, reads each recording once and leaves the
media and upload state untouched. Omit `--mismatches` to skip the comparisons
between different recordings, whose count grows quadratically with the archive.
An unexpected match or rejection produces a nonzero exit code.
