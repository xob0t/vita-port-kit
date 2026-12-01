using System.Collections.Generic;
using UnityEngine;

// A game's sound lookups by name (every Dictionary<string, AudioClip> indexer in its code, sent here by the
// rewriter's clip lookup pass) go through Get, which logs a name that isn't there (KIT_CLIP_MISSING <name>) and then
// throws as the dictionary would. The PS Vita's IL2CPP stack traces stop at Dictionary.get_Item, so a
// KeyNotFoundException in the log said nothing of which sound was looked up too early.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Clips
    {
        public static AudioClip Get(Dictionary<string, AudioClip> clips, string name)
        {
            AudioClip clip;
            if (clips.TryGetValue(name, out clip)) return clip;
            Debug.Log("KIT_CLIP_MISSING " + name + " (" + clips.Count + " clips loaded) at " + Time.realtimeSinceStartup.ToString("F2") + " s");
            return clips[name];
        }
    }
}
