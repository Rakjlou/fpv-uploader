# Flight synchronization review

The archive supports keeping one linear clock per power-on. The global search found
the correct session alignment in all 13 recordings. The most useful changes were to
fit both ends of that clock together and check where the evidence comes from.

## What changed

1. **Frame timing.** Use the first recorded frame as time zero for the overlay,
   chapters and start offset. Preserve the gaps from missing DVR packets. Count
   a frame pair only when its duration and all three motion estimates are usable.
2. **Global search.** Keep the masked FFT correlation across offsets and drift
   rates. Compare competing clocks at the first usable pair so a nonzero timestamp
   origin cannot turn a nearby drift rate into a distant rival. The peak ratio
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

Earlier fixes correctly allowed isolated windows to disagree. The old 80% rule
also allowed a sustained timing change near the end. The render now stops when
three consecutive usable windows each miss the model by more than 50 ms and
their residuals have a standard deviation of 20 ms or less. The agreeing windows must
also span at least half the video/log overlap. This limits how far a short cluster
of good measurements can be extrapolated. It does not require continuous motion
or telemetry through the disarmed gaps.

## Replay results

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
