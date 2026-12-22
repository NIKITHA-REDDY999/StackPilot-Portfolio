# Incident management

A persistent incident records a diagnostic condition and its supporting evidence. Its timeline and notification state persist separately from transient Docker reads.

- Create or update one active incident per deployment and diagnostic condition. Further observations update the same incident rather than creating new records for a continuous failure.
- Keep open, acknowledged, investigating and resolved statuses. Record timestamps for state transitions. Allow automatic recovery when a reliable success threshold has been reached.
- Create in-app notifications for meaningful state transitions. Apply cooldowns to repeated alerts. Preserve unread state across browser refresh and backend restart.
- Derive authorization from the associated project owner for incident views, timeline entries, notifications and mutation requests. State changes require the existing CSRF protection.
- The controlled HTTP fixture created a real incident and in-app alert. See the acceptance report (private test evidence) for recovery, acknowledgement and persistence verification.
