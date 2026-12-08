---
pypi/posthog: patch
---

Local evaluation of version 1 flags reads dates as the flags service does when the flag definitions give the project's timezone. A date, or a date and time without a UTC offset, in a filter or in a person or group property is read as a wall clock in that timezone, and a relative date such as `-7d` counts back on its wall clock. A `date` property value is midnight there, and a `datetime` without a timezone is a wall clock there, as in a remote evaluation. A wall clock that a daylight saving transition repeats is its earlier instant, and one that a transition skips makes the condition inconclusive, so the flag falls back to remote evaluation. So does a number in a string, such as `20240601`, which the flags service reads as Unix seconds. Without a timezone, or with one that does not resolve here, dates are read in UTC as before.
