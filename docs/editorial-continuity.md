# Editorial continuity for tutorial review

Use the continuity planner after reviewing frame evidence and locating the actual spoken cues. The result is an unsigned plan for editorial preview. Existing production approval gates apply before final rendering.

Run the local planner with a private input file.

```sh
python -m pipeline.editorial_continuity /path/to/private-review.json > /path/to/private-plan.json
```

The input uses whole frames at the selected review frame rate. Source positions and narration positions use separate clocks. The editor supplies observed interaction and result frames from the recording. The planner needs no provider calls or project media uploads.

| Field | Meaning |
| --- | --- |
| `fps`, `source_frames` | Review frame rate and exclusive source boundary on that frame grid |
| `beats` | Ordered objects with `narration_end`, selected half-open source `ranges`, and a `label`. An optional `reading_end` allows the planner to extend the final range into reviewed footage. |
| `actions` | Objects with `label`, observed `approach` and `response` source frames, and a `kind` of `navigation`, `configuration`, `deployment`, or `verification` |
| `quiet_frames` | Candidate pauses on the original narration clock. Verify them against decoded audio in the preview renderer. |
| `chapters` | Objects with `text`, the first suitable visible `source_frame`, a spoken `narration_frame`, allowed `max_lag`, desired `duration`, and exclusive source `safe_until` |

The planner joins adjacent source ranges and keeps every selected range at original speed. Review omitted ranges against the recording to identify repeated waiting and preserve distinct pointer, click, and loading states. Protected interactions must fit into an uninterrupted source span through their result. Configuration results need at least 1.5 seconds of recorded reading time, deployment results 2 seconds, and version verification 2.5 seconds. Simple navigation has no additional reading minimum.

A beat that needs more picture time declares the exact number of extra frames at a candidate pause. Preserve all narration samples and insert silence only after verifying the boundary in the audio. If there is insufficient reviewed source or no verified quiet point, resolve the reported editorial conflict before rendering. A title starts when its visual anchor and shifted spoken cue are both available. If the safe window is too late or has disappeared, review and move the anchor.

Use the returned half-open output and source ranges in the preview renderer. Apply the project title style, maintain the source aspect ratio, and verify audio and displayed titles in the actual preview. Store the private source ranges, editorial decisions and preview with the project checkpoint.
