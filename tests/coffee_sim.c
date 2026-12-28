/* Faithful Maelstrom CoffeeLdr COFF loader simulator for testing under Wine.
 * Mirrors section mapping, SecMap indexing, FunMap indirection for imports and
 * relocation formulas from payloads/Demon/src/core/CoffeeLdr.c. */
#include <windows.h>
#include <winsock2.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

typedef struct { BYTE *Ptr; DWORD Size; } SECMAP;

#pragma pack(push, 1)
typedef struct {
    char Name[8];
    uint32_t Value;
    int16_t SectionNumber;
    uint16_t Type;
    uint8_t StorageClass;
    uint8_t NumberOfAuxSymbols;
} CSYM;
typedef struct { uint32_t VirtualAddress; uint32_t SymbolTableIndex; uint16_t Type; } CRELOC;
typedef struct {
    char Name[8]; uint32_t VirtualSize, VirtualAddress, SizeOfRawData, PointerToRawData,
         PointerToRelocations, PointerToLinenumbers;
    uint16_t NumberOfRelocations, NumberOfLinenumbers; uint32_t Characteristics;
} CSEC;
#pragma pack(pop)

#define PAGE_ALLIGN(s) (((s) + 4095) & ~((SIZE_T)4095))

static SECMAP *g_secmap = NULL;
static CSEC *g_secs = NULL;
static int g_nsec = 0;
static LONG CALLBACK veh(PEXCEPTION_POINTERS ep) {
    DWORD code = ep->ExceptionRecord->ExceptionCode;
    uintptr_t rip = (uintptr_t)ep->ContextRecord->Rip;
    fprintf(stderr, "\n[VEH] EXC code=0x%lx rip=%p rax=%p rbx=%p rcx=%p rdx=%p rsp=%p\n", code, (void*)rip,
        (void*)ep->ContextRecord->Rax, (void*)ep->ContextRecord->Rbx, (void*)ep->ContextRecord->Rcx,
        (void*)ep->ContextRecord->Rdx, (void*)ep->ContextRecord->Rsp);
    for (int i=0;i<g_nsec;i++) {
        uintptr_t a = (uintptr_t)g_secmap[i].Ptr;
        uintptr_t sz = (uintptr_t)g_secmap[i].Size;
        if (rip >= a && rip < a + sz) {
            fprintf(stderr, "[VEH] rip in section idx=%d name=%s offset=0x%zx\n", i, g_secs[i].Name, (size_t)(rip - a));
        }
    }
    fflush(stderr);
    ExitProcess(99);
    return EXCEPTION_CONTINUE_SEARCH;
}
static void __cdecl sim_BeaconPrintf(int type, const char *fmt, ...) {
    va_list ap; va_start(ap, fmt);
    (void)type;
    vprintf(fmt, ap);
    fflush(stdout);
    va_end(ap);
}

static void *resolve_import(const char *s) {
    /* s is after __imp_ */
    const char *dollar = strchr(s, '$');
    if (!dollar) {
        if (strcmp(s, "BeaconPrintf") == 0) return (void*)sim_BeaconPrintf;
        fprintf(stderr, "SIM: unknown Beacon import __imp_%s\n", s);
        ExitProcess(90);
    }
    char dll[64] = {0};
    size_t dl = (size_t)(dollar - s);
    if (dl >= sizeof(dll)) dl = sizeof(dll) - 1;
    memcpy(dll, s, dl);
    HMODULE h = GetModuleHandleA(dll);
    if (!h) h = LoadLibraryA(dll);
    if (!h) { fprintf(stderr, "SIM: LoadLibrary %s failed\n", dll); ExitProcess(91); }
    void *p = (void*)GetProcAddress(h, dollar + 1);
    if (!p) { fprintf(stderr, "SIM: GetProcAddress %s%s failed\n", s, ""); ExitProcess(92); }
    return p;
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: coffee_sim <file.o> <packed-args-file> [timeout_ms]\n"); return 2; }
    FILE *f = fopen(argv[1], "rb"); if (!f) { perror("open o"); return 2; }
    fseek(f, 0, SEEK_END); long fsz = ftell(f); fseek(f, 0, SEEK_SET);
    BYTE *raw = (BYTE*)malloc(fsz); fread(raw, 1, fsz, f); fclose(f);

    uint16_t nsec = *(uint16_t*)(raw + 2);
    uint32_t symptr = *(uint32_t*)(raw + 8);
    uint32_t nsym = *(uint32_t*)(raw + 12);
    CSEC *secs = (CSEC*)(raw + 20);
    CSYM *syms = (CSYM*)(raw + symptr);
    char *strtab = (char*)(raw + symptr + (size_t)nsym * 18);

    SECMAP *secmap = (SECMAP*)calloc(nsec, sizeof(SECMAP));
    g_secmap = secmap; g_secs = secs; g_nsec = nsec;
    AddVectoredExceptionHandler(1, veh);
    SIZE_T bofsize = 0;
    for (int i = 0; i < nsec; i++) {
        bofsize += secs[i].SizeOfRawData;
        bofsize = PAGE_ALLIGN(bofsize);
    }
    bofsize += (nsec * 1024 * sizeof(void*)); /* generous FunMap area at bottom like CoffeeLdr */
    BYTE *base = (BYTE*)VirtualAlloc(NULL, bofsize + 0x10000, MEM_RESERVE | MEM_COMMIT, PAGE_EXECUTE_READWRITE);
    if (!base) { fprintf(stderr, "VirtualAlloc failed\n"); return 3; }

    BYTE *next = base;
    for (int i = 0; i < nsec; i++) {
        secmap[i].Ptr = next;
        secmap[i].Size = secs[i].SizeOfRawData;
        next += secs[i].SizeOfRawData;
        next = (BYTE*)PAGE_ALLIGN((uintptr_t)next);
        if (secs[i].SizeOfRawData > 0) memcpy(secmap[i].Ptr, raw + secs[i].PointerToRawData, secs[i].SizeOfRawData);
    }
    BYTE *funmap = next;

    DWORD *sym_resolved_sec = (DWORD*)calloc(nsym, sizeof(DWORD)); (void)sym_resolved_sec;
    UINT32 funcCount = 0;
    int rel_count = 0, imp_count = 0;

    for (int si = 0; si < nsec; si++) {
        CSEC *s = &secs[si];
        CRELOC *rel = (CRELOC*)(raw + s->PointerToRelocations);
        for (int r = 0; r < s->NumberOfRelocations; r++) {
            BYTE *relAddr = secmap[si].Ptr + rel[r].VirtualAddress;
            uint32_t idx = rel[r].SymbolTableIndex;
            CSYM *sym = (CSYM*)((BYTE*)syms + (size_t)idx * 18);
            char namebuf[9] = {0};
            const char *sname;
            uint32_t n1 = *(uint32_t*)sym->Name;
            if (n1 == 0) sname = strtab + (*(uint32_t*)(sym->Name + 4));
            else { memcpy(namebuf, sym->Name, 8); sname = namebuf; }
            uint16_t typ = rel[r].Type;

            void *funcPtr = NULL;
            uintptr_t symSecAddr = 0;
            if (strncmp(sname, "__imp_", 6) == 0) {
                funcPtr = resolve_import(sname + 6);
                imp_count++;
            } else {
                if (sym->SectionNumber <= 0) {
                    fprintf(stderr, "SIM: non-import symbol %s SectionNumber=%d\n", sname, sym->SectionNumber);
                    return 94;
                }
                symSecAddr = (uintptr_t)secmap[sym->SectionNumber - 1].Ptr;
            }

            if (typ == IMAGE_REL_AMD64_REL32 && funcPtr != NULL) {
                uintptr_t slot = (uintptr_t)funmap + (uintptr_t)(funcCount++) * sizeof(void*);
                *(void**)slot = funcPtr;
                uint32_t off = (uint32_t)(slot - (uintptr_t)relAddr - 4);
                *(uint32_t*)relAddr = off;

            } else if (typ == IMAGE_REL_AMD64_REL32 && funcPtr == NULL) {
                uint64_t off = *(uint32_t*)relAddr;
                off += (uint64_t)symSecAddr - (uint64_t)(uintptr_t)relAddr - 4;
                *(uint32_t*)relAddr = (uint32_t)off;
            } else if (typ >= IMAGE_REL_AMD64_REL32_1 && typ <= IMAGE_REL_AMD64_REL32_5 && funcPtr == NULL) {
                int n = typ - IMAGE_REL_AMD64_REL32;
                uint64_t off = *(uint32_t*)relAddr;
                off += (uint64_t)symSecAddr - (uint64_t)(uintptr_t)relAddr - 4 - n;
                *(uint32_t*)relAddr = (uint32_t)off;
            } else if (typ == IMAGE_REL_AMD64_ADDR32NB && funcPtr == NULL) {
                uint64_t off = *(uint32_t*)relAddr;
                off += (uint64_t)symSecAddr - (uint64_t)(uintptr_t)relAddr;
                *(uint32_t*)relAddr = (uint32_t)off;
            } else if (typ == IMAGE_REL_AMD64_ADDR64 && funcPtr == NULL) {
                *(uintptr_t*)relAddr = *(uintptr_t*)relAddr + symSecAddr;
            } else {
                fprintf(stderr, "SIM: unsupported reloc type=0x%x funcPtr=%p sym=%s\n", typ, funcPtr, sname);
                return 95;
            }
            rel_count++;
        }
    }
    printf("[SIM] mapped %d sections, bofsize=%zu, processed %d relocs (%d imports)\n", nsec, bofsize, rel_count, imp_count);
    fflush(stdout);

    /* find go entry */
    void *entry = NULL;
    for (uint32_t i = 0; i < nsym; ) {
        CSYM *sym = (CSYM*)((BYTE*)syms + i * 18);
        char namebuf[9] = {0}; const char *sname;
        if (*(uint32_t*)sym->Name == 0) sname = strtab + (*(uint32_t*)(sym->Name + 4));
        else { memcpy(namebuf, sym->Name, 8); sname = namebuf; }
        if (strcmp(sname, "go") == 0 && sym->SectionNumber > 0) {
            entry = secmap[sym->SectionNumber - 1].Ptr + sym->Value;
            break;
        }
        i += 1 + sym->NumberOfAuxSymbols;
    }
    if (!entry) { fprintf(stderr, "SIM: go entry not found\n"); return 4; }

    FILE *fa = fopen(argv[2], "rb"); if (!fa) { perror("open args"); return 5; }
    fseek(fa, 0, SEEK_END); long alen = ftell(fa); fseek(fa, 0, SEEK_SET);
    BYTE *abuf = (BYTE*)malloc(alen); fread(abuf, 1, alen, fa); fclose(fa);

    int (*go_fn)(const char *, int) = (int (*)(const char *, int))entry;
    printf("[SIM] calling go(buf, %ld) at %p ...\n", alen, entry);
    fflush(stdout);
    int rc = go_fn((const char*)abuf, (int)alen);
    printf("[SIM] go returned rc=%d\n", rc);
    fflush(stdout);
    return 0;
}
