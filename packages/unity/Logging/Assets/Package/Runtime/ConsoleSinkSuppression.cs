using System;

namespace Outernet.Logging
{
    // Active while the logcat relay forwards a line on the reader thread; the Unity
    // console sink skips such events so relayed lines do not re-print into logcat.
    internal static class ConsoleSinkSuppression
    {
        [ThreadStatic] internal static bool active;
    }
}
