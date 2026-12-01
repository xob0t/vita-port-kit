using System;
using System.Collections.Generic;
using System.Linq;
using Mono.Cecil;
using Mono.Cecil.Cil;

// Passes that send engine calls in the game's code through KitCompat rules, for any game: Resources loads timed,
// vsync kept on the PS Vita, the measuring builds' exception tracing (KIT_TRACE), Rewired's platform. A port runs
// the ones it lists (PortPasses); each needs its KitCompat class (compat/LoadTimer.cs, VSync.cs, Trace.cs,
// RewiredPlatform.cs). The game's own passes are in the port's rewriter files.
// Part of the assembly rewriter; see DowngradeAssemblies.cs.
partial class DowngradeAssemblies
{
    // Every Resources.Load and Resources.LoadAll call in the game's code goes to KitCompat LoadTimer's method of the
    // same name and parameters (generic ones with the same type argument), which times it (compat/LoadTimer.cs).
    static int RouteResourceLoads(ModuleDefinition module)
    {
        TypeDefinition timer = compat["KitCompat.LoadTimer"];
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types))
            foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody))
                foreach (Instruction call in method.Body.Instructions)
                {
                    var called = call.Operand as MethodReference;
                    if ((call.OpCode != OpCodes.Call && call.OpCode != OpCodes.Callvirt) || called == null ||
                        called.DeclaringType.FullName != "UnityEngine.Resources" || (called.Name != "Load" && called.Name != "LoadAll"))
                        continue;
                    var generic = called as GenericInstanceMethod;
                    MethodReference element = generic != null ? generic.ElementMethod : called;
                    MethodDefinition target = timer.Methods.FirstOrDefault(m =>
                        m.Name == element.Name && m.Parameters.Count == element.Parameters.Count &&
                        m.HasGenericParameters == element.HasGenericParameters &&
                        m.Parameters.Select(p => p.ParameterType.FullName).SequenceEqual(element.Parameters.Select(p => p.ParameterType.FullName)));
                    if (target == null) continue;
                    MethodReference replacement = module.ImportReference(target);
                    if (generic != null)
                    {
                        var instance = new GenericInstanceMethod(replacement);
                        foreach (TypeReference argument in generic.GenericArguments) instance.GenericArguments.Add(argument);
                        replacement = instance;
                    }
                    call.OpCode = OpCodes.Call;
                    call.Operand = replacement;
                    count++;
                }
        return count;
    }

    // Every QualitySettings.vSyncCount write in the game's code goes to KitCompat VSync.Set, which keeps vsync on
    // on the PS Vita (compat/VSync.cs).
    static int RouteVSync(ModuleDefinition module)
    {
        MethodReference set = CompatMethod(module, "VSync", "Set");
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types))
            foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody))
                foreach (Instruction call in method.Body.Instructions)
                {
                    var called = call.Operand as MethodReference;
                    if (call.OpCode != OpCodes.Call || called == null || called.Name != "set_vSyncCount" ||
                        called.DeclaringType.FullName != "UnityEngine.QualitySettings")
                        continue;
                    call.Operand = set;
                    count++;
                }
        return count;
    }

    // Build switch KIT_TRACE: each method of the types KIT_TRACE_TYPES names (full names or prefixes, comma-
    // separated) runs in try { ... } catch (Exception e) { KitCompat.Trace.Caught(e, "Type.Method"); throw; }
    // (compat/Trace.cs). Each ret becomes a leave to one ret after the handler (through a local for the value).
    // Constructors and methods with tail calls are left as they are.
    static int TraceExceptions(ModuleDefinition module)
    {
        string[] wanted = (Environment.GetEnvironmentVariable("KIT_TRACE_TYPES") ?? "")
            .Split(new[] { ',' }, StringSplitOptions.RemoveEmptyEntries).Select(s => s.Trim()).ToArray();
        string[] calls = (Environment.GetEnvironmentVariable("KIT_TRACE_CALLS") ?? "")
            .Split(new[] { ',' }, StringSplitOptions.RemoveEmptyEntries).Select(s => s.Trim()).ToArray();
        int logged = 0;
        if (calls.Length > 0)
        {
            // KIT_TRACE_CALLS: methods named Type.Method (the type's own name) log their entry (Trace.Called).
            MethodReference called = CompatMethod(module, "Trace", "Called");
            foreach (TypeDefinition type in AllTypes(module.Types))
                foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody && calls.Contains(type.Name + "." + m.Name)))
                {
                    WidenBranches(method.Body);
                    Prepend(method, Instruction.Create(OpCodes.Ldstr, type.Name + "." + method.Name), Instruction.Create(OpCodes.Call, called));
                    logged++;
                }
        }
        if (wanted.Length == 0) return logged;
        MethodReference caught = CompatMethod(module, "Trace", "Caught");
        TypeReference exceptionType = new TypeReference("System", "Exception", module, module.TypeSystem.CoreLibrary);
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types))
        {
            string fullName = type.FullName.Replace('/', '.');
            if (!wanted.Any(w => fullName == w || fullName.StartsWith(w)) &&
                !(type.IsNested && wanted.Any(w => type.DeclaringType.FullName.Replace('/', '.').StartsWith(w))))
                continue;
            foreach (MethodDefinition method in type.Methods)
            {
                if (!method.HasBody || method.IsConstructor || method.Body.Instructions.Count == 0 ||
                    method.Body.Instructions.Any(i => i.OpCode == OpCodes.Tail || i.OpCode == OpCodes.Localloc))
                    continue;
                MethodBody body = method.Body;
                WidenBranches(body);
                ILProcessor il = body.GetILProcessor();
                bool returns = method.ReturnType.FullName != "System.Void";
                VariableDefinition result = null;
                if (returns)
                {
                    result = new VariableDefinition(method.ReturnType);
                    body.Variables.Add(result);
                }
                Instruction end = returns ? Instruction.Create(OpCodes.Ldloc, result) : Instruction.Create(OpCodes.Nop);
                Instruction tryStart = body.Instructions[0];
                foreach (Instruction ret in body.Instructions.Where(i => i.OpCode == OpCodes.Ret).ToList())
                {
                    if (returns)
                    {
                        // The ret itself becomes the stloc (branches to it stay right), then a leave.
                        ret.OpCode = OpCodes.Stloc;
                        ret.Operand = result;
                        il.InsertAfter(ret, Instruction.Create(OpCodes.Leave, end));
                    }
                    else
                    {
                        ret.OpCode = OpCodes.Leave;
                        ret.Operand = end;
                    }
                }
                // A body that ends in throw or a loop: its last instruction ends the try as it is.
                Instruction handlerStart = Instruction.Create(OpCodes.Ldstr, type.Name + "." + method.Name);
                il.Append(handlerStart);
                il.Append(Instruction.Create(OpCodes.Call, caught));
                il.Append(Instruction.Create(OpCodes.Rethrow));
                il.Append(end);
                il.Append(Instruction.Create(OpCodes.Ret));
                body.ExceptionHandlers.Add(new ExceptionHandler(ExceptionHandlerType.Catch)
                {
                    TryStart = tryStart,
                    TryEnd = handlerStart,
                    HandlerStart = handlerStart,
                    HandlerEnd = end,
                    CatchType = exceptionType,
                });
                count++;
            }
        }
        return count + logged;
    }

    // Rewired's InputManager (compiled into the game's firstpass assembly) sets its platform from
    // the build target's defines, so the game's says Windows (Platform 1) and Mono. On the PS Vita
    // Rewired then matched the pad against the Windows entries of its controller database, found
    // nothing, and left it unmapped: no button worked, and the game kept its keyboard glyphs. Each
    // constant stored to platform or scriptingBackend goes through KitCompat RewiredPlatform, which
    // answers PSVita and IL2CPP there; the database's PS Vita entries match the pad ("PS Vita").
    // Each field is its own rule: the scriptingBackend stores would hide a miss in the platform ones.
    static int PatchRewiredPlatform(ModuleDefinition module)
    {
        TypeDefinition type = GameType(module, "Rewired.InputManager");
        if (type == null) return 0;
        MethodDefinition detect = type.Methods.Single(m => m.Name == "DetectPlatform");
        int platforms = 0, backends = 0;
        foreach (Instruction store in detect.Body.Instructions.ToArray())
        {
            var field = store.Operand as FieldReference;
            if (store.OpCode != OpCodes.Stfld || field == null || (field.Name != "platform" && field.Name != "scriptingBackend")) continue;
            string name = field.Name == "platform" ? "Platform" : "ScriptingBackend";
            InsertBeforeRetarget(detect, store, Instruction.Create(OpCodes.Call, CompatMethod(module, "RewiredPlatform", name)));
            if (field.Name == "platform") platforms++;
            else backends++;
        }
        Count("rewired DetectPlatform platform", platforms);
        // Rewired releases before its IL2CPP support have no scriptingBackend field.
        if (type.Fields.Any(f => f.Name == "scriptingBackend")) Count("rewired DetectPlatform scriptingBackend", backends);
        return platforms + backends;
    }
}
