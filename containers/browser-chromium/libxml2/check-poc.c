/* Parses a file in recovery mode (XML_PARSE_RECOVER), which is enough for
 * the CVE-2026-6653 reproducer. The image build runs it with
 * AddressSanitizer: on Debian's unpatched libxml2 it reports a
 * heap-use-after-free in xmlParseInternalSubset, with the fix it exits 0. */
#include <stdio.h>
#include <stdlib.h>
#include <libxml/parser.h>

static void quiet(void *ctx, const char *msg, ...) { (void)ctx; (void)msg; }

int main(int argc, char **argv) {
    FILE *f;
    char *buf;
    long size;
    xmlDocPtr doc;

    if (argc != 2 || !(f = fopen(argv[1], "rb")))
        return 2;
    fseek(f, 0, SEEK_END);
    size = ftell(f);
    rewind(f);
    buf = malloc(size);
    if (!buf || fread(buf, 1, size, f) != (size_t)size)
        return 2;
    fclose(f);
    xmlSetGenericErrorFunc(NULL, quiet);
    doc = xmlReadMemory(buf, (int)size, "poc.xml", NULL, XML_PARSE_RECOVER);
    xmlFreeDoc(doc);
    xmlCleanupParser();
    free(buf);
    return 0;
}
