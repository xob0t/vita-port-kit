using System;
using System.Collections.Generic;
using UnityEngine;

// Where an exception went (build switch KIT_TRACE, rewriter TraceExceptions): each method of the traced types
// catches what passes through it, logs it here and rethrows it. On the PS Vita an exception IL2CPP raises
// itself (a null reference) reaches the log with an empty stack trace; the KIT_TRACE lines of one exception,
// innermost first, are its stack within the traced types. At most Limit lines, so a per-frame exception doesn't
// fill the log.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Trace
    {
        const int Limit = 300;
        static int lines;
        static readonly Dictionary<string, int> seen = new Dictionary<string, int>();

        // KIT_TRACE_CALLS: a named method was entered (its first eight entries).
        public static void Called(string method)
        {
            if (lines >= Limit) return;
            string key = "call " + method;
            int count;
            seen.TryGetValue(key, out count);
            seen[key] = count + 1;
            if (count >= 8) return;
            lines++;
            Debug.Log("KIT_CALL " + method + " at " + Time.realtimeSinceStartup.ToString("F2") + " s, frame " + Time.frameCount);
        }

        public static void Caught(Exception exception, string method)
        {
            if (lines >= Limit) return;
            string key = method + " " + exception.GetType().Name;
            int count;
            seen.TryGetValue(key, out count);
            seen[key] = count + 1;
            if (count >= 3) return;  // the same exception in the same method: the first three
            lines++;
            Debug.Log("KIT_TRACE " + method + ": " + exception.GetType().Name + ": " + exception.Message +
                      (count == 2 ? " (no more of these)" : ""));
        }
    }
}
