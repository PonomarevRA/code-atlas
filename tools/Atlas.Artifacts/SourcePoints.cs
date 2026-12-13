using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Security.Cryptography;

namespace Atlas.Artifacts;

internal sealed class SourcePoints : IDisposable
{
    private readonly MetadataReaderProvider? provider;
    private readonly MetadataReader? symbols;
    private readonly List<string> diagnostics;
    private int remaining = 4096;
    private int documentCharacters = 200000;

    public string Status { get; } = "absent";

    /// <summary>Verify the explicit Portable PDB once. Never open CodeView or Source Link paths.</summary>
    internal SourcePoints(PEReader pe, string? path, List<string> diagnostics)
    {
        this.diagnostics = diagnostics;
        if (path is null) return;
        try
        {
            using var stream = File.OpenRead(path);
            provider = MetadataReaderProvider.FromPortablePdbStream(stream,
                MetadataStreamOptions.LeaveOpen | MetadataStreamOptions.PrefetchMetadata);
            var reader = provider.GetMetadataReader();
            if (!Matches(pe, reader.DebugMetadataHeader!, stream))
            {
                diagnostics.Add("pdb-mismatch");
                Status = "mismatch";
                return;
            }
            symbols = reader;
            Status = "matched";
        }
        catch (Exception)
        {
            diagnostics.Add("pdb-invalid");
            Status = "invalid";
        }
    }

    public void Dispose() => provider?.Dispose();

    /// <summary>Index bounded sequence points for reverse navigation. Exact document identity still requires host verification.</summary>
    internal void Attach(MethodDefinitionHandle method, Dictionary<string, object> metadata)
    {
        if (symbols is null) return;
        try
        {
            var debug = symbols.GetMethodDebugInformation(method.ToDebugInformationHandle());
            var kickoff = debug.GetStateMachineKickoffMethod();
            if (!kickoff.IsNil) metadata["kickoffToken"] = MetadataTokens.GetToken(kickoff);
            var points = new List<object>();
            foreach (var point in debug.GetSequencePoints())
            {
                if (point.IsHidden) continue;
                if (points.Count >= 1024 || remaining == 0 || documentCharacters <= 0)
                {
                    if (!diagnostics.Contains("pdb-points-truncated")) diagnostics.Add("pdb-points-truncated");
                    break;
                }
                var document = symbols.GetDocument(point.Document.IsNil ? debug.Document : point.Document);
                var name = Path.GetFileName(symbols.GetString(document.Name).Replace('\\', '/'));
                if (name.Length > 255)
                {
                    if (!diagnostics.Contains("pdb-name-too-long")) diagnostics.Add("pdb-name-too-long");
                    break;
                }
                remaining--;
                documentCharacters -= name.Length;
                string algorithm = symbols.GetGuid(document.HashAlgorithm).ToString() switch
                {
                    "8829d00f-11b8-4213-878b-770e8597ac16" => "sha256",
                    "ff1816ec-aa5e-4d10-87f7-6f4963833460" => "sha1",
                    _ => "unknown"
                };
                var hash = symbols.GetBlobReader(document.Hash);
                string checksum = hash.Length is 20 or 32 ? Convert.ToHexStringLower(hash.ReadBytes(hash.Length)) : "";
                points.Add(new {
                    document = name, algorithm, checksum,
                    line = point.StartLine, column = point.StartColumn, endLine = point.EndLine,
                    endColumn = point.EndColumn, offset = point.Offset
                });
            }
            metadata["sequencePoints"] = points;
        }
        catch (Exception)
        {
            if (!diagnostics.Contains("pdb-points-invalid")) diagnostics.Add("pdb-points-invalid");
        }
    }

    /// <summary>The compiler hashes the Portable PDB with the 20-byte content ID still zeroed.</summary>
    private static bool Matches(PEReader pe, DebugMetadataHeader header, Stream stream)
    {
        var id = new BlobContentId(header.Id);
        bool paired = false;
        foreach (var entry in pe.ReadDebugDirectory())
        {
            if (entry.Type == DebugDirectoryEntryType.CodeView && entry.IsPortableCodeView)
            {
                var codeView = pe.ReadCodeViewDebugDirectoryData(entry);
                paired |= codeView.Guid == id.Guid && entry.Stamp == id.Stamp && codeView.Age == 1;
            }
            if (entry.Type != DebugDirectoryEntryType.PdbChecksum) continue;
            var expected = pe.ReadPdbChecksumDebugDirectoryData(entry);
            if (expected.AlgorithmName is not ("SHA256" or "SHA384" or "SHA512" or "SHA1")) return false;
            using var hash = IncrementalHash.CreateHash(new HashAlgorithmName(expected.AlgorithmName));
            stream.Position = 0;
            byte[] buffer = new byte[65536];
            int count;
            while ((count = stream.Read(buffer)) > 0)
            {
                long start = stream.Position - count;
                int left = (int)Math.Clamp(header.IdStartOffset - start, 0, count);
                int right = (int)Math.Clamp(header.IdStartOffset + 20L - start, 0, count);
                Array.Clear(buffer, left, right - left);
                hash.AppendData(buffer, 0, count);
            }
            if (!hash.GetHashAndReset().AsSpan().SequenceEqual(expected.Checksum.AsSpan())) return false;
        }
        return paired;
    }
}
