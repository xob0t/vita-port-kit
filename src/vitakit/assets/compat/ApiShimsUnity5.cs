using UnityEngine;

// Unity 5.x types and members that 2018.2 lacks, by the naming convention in Compat2018.cs, for a game built with
// Unity 5 (ApiShims.cs has the newer Unity versions'). Kept apart: a port of a newer game may have shims of its own
// under these names.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    // Unity 5.5's instance members, extension methods of ImageConversion since 2017.1.
    public static class UnityEngine_Texture2D
    {
        public static byte[] EncodeToPNG(Texture2D texture) { return ImageConversion.EncodeToPNG(texture); }
        public static bool LoadImage(Texture2D texture, byte[] data) { return ImageConversion.LoadImage(texture, data); }
    }

    // Unity 5.5's name for allowHDR (the standard image effects read it).
    public static class UnityEngine_Camera
    {
        public static bool get_hdr(Camera camera) { return camera.allowHDR; }
    }

    // The PS Vita's player has no MovieTexture. A movie here never plays, so a player of one goes straight on. A
    // Texture, as a game may put one in RawImage.texture: IL2CPP's C++ doesn't compile the call with another type
    // (Mono doesn't check).
    public class UnityEngine_MovieTexture : Texture
    {
        public bool isPlaying { get { return false; } }
        public void Play() { }
        public void Stop() { }
    }
}
