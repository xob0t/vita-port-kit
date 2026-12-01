using System;
using System.Collections.Generic;
using System.Linq;
using Mono.Cecil;
using Mono.Cecil.Cil;

// Writes a copy of an assembly whose methods do nothing and return defaults, for
// wrappers of native libraries a target platform lacks (e.g. Steamworks.NET on
// PS Vita). P/Invoke declarations become ordinary stubbed methods, so the native
// library is never loaded. Strings return "" and booleans false.
// With names after the paths, only the types in those namespaces, or of those full names, are stubbed (with their
// nested types); the rest of the assembly stays as it was.
// With --libraries <library>,<library>..., only the P/Invoke declarations into those native libraries become methods
// that throw DllNotFoundException, as calling into a missing library does on desktop players (the game's own checks
// catch it); the rest of the assembly is kept.
// With --native-only, only the P/Invoke declarations become stubs and the managed code stays: FMOD for Unity's
// wrapper then gets RESULT.OK (0) and empty handles from every native call, and its own logic still runs.
// With --redirect <assembly.dll> <type>, a P/Invoke the type has a public static method of the same name for
// calls it instead (FMOD for Unity's into a KitCompat class that plays FMOD's events on Unity's audio), and the
// others log their name once through the type's Unsupported(string) and return OK.
// The method's parameters are the P/Invoke's with the wrapper's own types taken out: an enum is its underlying
// integer; a ref or out of a primitive (int, uint, float, bool, IntPtr, ...) stays one; any other ref or out, and
// a struct passed by value, is the address of the variable (IntPtr); arrays of primitives and strings stay.
// A public static FMOD_ method of the type that no P/Invoke matches is reported (NO MATCH) and fails the run.
// Usage: StubAssembly <input.dll> <output.dll> [--native-only [--redirect <assembly.dll> <type>]]
//        StubAssembly <input.dll> <output.dll> --libraries <library>,<library>...
//        StubAssembly <input.dll> <output.dll> [namespace or type ...]
class StubAssembly
{
    static int Main(string[] args)
    {
        int count = 0, redirected = 0;
        bool nativeOnly = args.Length > 2 && args[2] == "--native-only";
        TypeDefinition target = null;
        MethodDefinition unsupported = null;
        if (nativeOnly && args.Length > 5 && args[3] == "--redirect")
        {
            AssemblyDefinition targetAssembly = AssemblyDefinition.ReadAssembly(args[4]);
            target = targetAssembly.MainModule.GetType(args[5]);
            if (target == null) throw new Exception(args[4] + " has no type " + args[5]);
            unsupported = target.Methods.FirstOrDefault(m => m.Name == "Unsupported" && m.IsStatic && m.Parameters.Count == 1);
        }
        HashSet<string> libraries = args.Length > 3 && args[2] == "--libraries"
            ? new HashSet<string>(args[3].Split(','), StringComparer.OrdinalIgnoreCase) : null;
        var names = new HashSet<string>(nativeOnly || libraries != null ? new string[0] : args.Skip(2));
        var used = new HashSet<MethodDefinition>();
        // The old bodies are never read, and nothing here resolves another assembly.
        using (var assembly = AssemblyDefinition.ReadAssembly(args[0]))
        {
            ModuleDefinition module = assembly.MainModule;
            foreach (TypeDefinition type in AllTypes(module.Types))
            {
                TypeDefinition top = type;
                while (top.DeclaringType != null) top = top.DeclaringType;
                if (names.Count > 0 && !names.Contains(top.Namespace) && !names.Contains(top.FullName)) continue;
                foreach (MethodDefinition method in type.Methods)
                {
                    if (method.IsAbstract || method.IsConstructor || method.IsRuntime) continue;
                    if (nativeOnly && !method.IsPInvokeImpl) continue;
                    string library = method.IsPInvokeImpl ? method.PInvokeInfo.Module.Name : null;
                    if (libraries != null && (library == null || !libraries.Contains(library))) continue;
                    string entryPoint = method.Name;
                    if (method.IsPInvokeImpl)
                    {
                        if (method.PInvokeInfo != null && !string.IsNullOrEmpty(method.PInvokeInfo.EntryPoint)) entryPoint = method.PInvokeInfo.EntryPoint;
                        method.PInvokeInfo = null; // Cecil's setter also sets IsPInvokeImpl
                        method.IsPInvokeImpl = false;
                        method.IsPreserveSig = false;
                        method.ImplAttributes = MethodImplAttributes.IL | MethodImplAttributes.Managed;
                    }
                    MethodDefinition implementation = target != null ? Find(target, entryPoint, method) : null;
                    if (libraries != null) Throw(method, library);
                    else if (implementation != null)
                    {
                        Forward(method, module.ImportReference(implementation));
                        used.Add(implementation);
                        redirected++;
                    }
                    else Stub(method, unsupported != null ? module.ImportReference(unsupported) : null, entryPoint);
                    count++;
                }
            }
            assembly.Write(args[1]);
        }
        Console.WriteLine("stubbed " + count + " methods" + (target != null ? ", " + redirected + " of them call " + target.FullName : ""));
        if (target == null) return 0;
        // A method of the type that no P/Invoke matched: its signature is wrong, or the wrapper changed.
        List<MethodDefinition> unmatched = target.Methods.Where(m => m.IsPublic && m.IsStatic && m.Name.StartsWith("FMOD_") && !used.Contains(m)).ToList();
        foreach (MethodDefinition m in unmatched) Console.WriteLine("NO MATCH " + m.FullName);
        return unmatched.Count > 0 ? 4 : 0;
    }

    static readonly HashSet<MetadataType> Primitives = new HashSet<MetadataType>
    {
        MetadataType.Boolean, MetadataType.Char, MetadataType.SByte, MetadataType.Byte, MetadataType.Int16, MetadataType.UInt16,
        MetadataType.Int32, MetadataType.UInt32, MetadataType.Int64, MetadataType.UInt64, MetadataType.Single, MetadataType.Double,
        MetadataType.IntPtr, MetadataType.UIntPtr,
    };

    enum Pass { Same, Address, ArgumentAddress }

    // The type a P/Invoke parameter (or return) has on the redirect's side, and how the argument is passed; null
    // when there is none (a delegate, an array of the wrapper's structs).
    static string Converted(TypeReference type, out Pass pass)
    {
        pass = Pass.Same;
        var byReference = type as ByReferenceType;
        if (byReference != null)
        {
            TypeReference element = byReference.ElementType;
            if (Primitives.Contains(element.MetadataType)) return element.FullName + "&";
            pass = Pass.Address;
            return "System.IntPtr";
        }
        if (type.MetadataType == MetadataType.Void || Primitives.Contains(type.MetadataType) || type.MetadataType == MetadataType.String)
            return type.FullName;
        if (type.IsValueType)
        {
            TypeDefinition definition = type.Resolve();
            if (definition != null && definition.IsEnum) return definition.Fields.First(f => !f.IsStatic).FieldType.FullName;
            pass = Pass.ArgumentAddress;
            return "System.IntPtr";
        }
        var array = type as ArrayType;
        if (array != null && (Primitives.Contains(array.ElementType.MetadataType) || array.ElementType.MetadataType == MetadataType.String))
            return type.FullName;
        return null;
    }

    static MethodDefinition Find(TypeDefinition target, string name, MethodDefinition method)
    {
        Pass pass;
        string returns = Converted(method.ReturnType, out pass);
        if (returns == null || pass != Pass.Same) return null;
        var parameters = new List<string>();
        foreach (ParameterDefinition parameter in method.Parameters)
        {
            string converted = Converted(parameter.ParameterType, out pass);
            if (converted == null) return null;
            parameters.Add(converted);
        }
        foreach (MethodDefinition candidate in target.Methods)
        {
            if (candidate.Name != name || !candidate.IsStatic || !candidate.IsPublic || candidate.Parameters.Count != parameters.Count) continue;
            if (candidate.ReturnType.FullName != returns) continue;
            bool same = true;
            for (int i = 0; i < parameters.Count && same; i++) same = candidate.Parameters[i].ParameterType.FullName == parameters[i];
            if (same) return candidate;
        }
        return null;
    }

    // The body: each argument as Converted says (an address through conv.u), the call, its result returned.
    static void Forward(MethodDefinition method, MethodReference implementation)
    {
        var body = new MethodBody(method);
        method.Body = body;
        ILProcessor il = body.GetILProcessor();
        foreach (ParameterDefinition parameter in method.Parameters)
        {
            Pass pass;
            Converted(parameter.ParameterType, out pass);
            if (pass == Pass.ArgumentAddress)
            {
                il.Emit(OpCodes.Ldarga, parameter);
                il.Emit(OpCodes.Conv_U);
                continue;
            }
            il.Emit(OpCodes.Ldarg, parameter);
            if (pass == Pass.Address) il.Emit(OpCodes.Conv_U);
        }
        il.Emit(OpCodes.Call, implementation);
        il.Emit(OpCodes.Ret);
    }

    static void Throw(MethodDefinition method, string library)
    {
        method.Body = new MethodBody(method);
        ILProcessor il = method.Body.GetILProcessor();
        MethodReference constructor = method.Module.ImportReference(typeof(DllNotFoundException).GetConstructor(new[] { typeof(string) }));
        il.Emit(OpCodes.Ldstr, library);
        il.Emit(OpCodes.Newobj, constructor);
        il.Emit(OpCodes.Throw);
    }

    // The stub, with a call of report(name) first when there is a report.
    static void Stub(MethodDefinition method, MethodReference report, string name)
    {
        Stub(method);
        if (report == null) return;
        ILProcessor il = method.Body.GetILProcessor();
        Instruction first = method.Body.Instructions[0];
        il.InsertBefore(first, Instruction.Create(OpCodes.Ldstr, name));
        il.InsertBefore(first, Instruction.Create(OpCodes.Call, report));
    }

    static void Stub(MethodDefinition method)
    {
        var body = new MethodBody(method);
        method.Body = body;
        ILProcessor il = body.GetILProcessor();
        // Out parameters must be assigned before returning.
        foreach (ParameterDefinition parameter in method.Parameters)
        {
            if (!parameter.IsOut || !(parameter.ParameterType is ByReferenceType)) continue;
            il.Emit(OpCodes.Ldarg, parameter);
            il.Emit(OpCodes.Initobj, ((ByReferenceType)parameter.ParameterType).ElementType);
        }
        TypeReference returns = method.ReturnType;
        // A reference has no default to return (ldnull there would be invalid IL).
        if (returns.IsByReference) throw new Exception(method.FullName + " returns by reference; there is no default to stub it with");
        if (returns.MetadataType == MetadataType.String) il.Emit(OpCodes.Ldstr, "");
        else if (returns.IsValueType || returns.IsGenericParameter)
        {
            var local = new VariableDefinition(returns);
            body.Variables.Add(local);
            body.InitLocals = true;
            il.Emit(OpCodes.Ldloca, local);
            il.Emit(OpCodes.Initobj, returns);
            il.Emit(OpCodes.Ldloc, local);
        }
        else if (returns.MetadataType != MetadataType.Void) il.Emit(OpCodes.Ldnull);
        il.Emit(OpCodes.Ret);
    }

    static IEnumerable<TypeDefinition> AllTypes(IEnumerable<TypeDefinition> types)
    {
        foreach (TypeDefinition type in types)
        {
            yield return type;
            foreach (TypeDefinition nested in AllTypes(type.NestedTypes)) yield return nested;
        }
    }
}
