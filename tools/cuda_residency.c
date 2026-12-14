// ABOUTME: Compare explicit migration with first-touch CUDA managed writes on one guest.
// ABOUTME: Check the entire CPU read after each GPU fill and identify the failing operation.
#include <cuda_runtime_api.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CHECK(op) do { cudaError_t err = (op); if (err != cudaSuccess) { \
    printf("pass=%d failed=%s code=%d %s\n", pass, #op, err, cudaGetErrorName(err)); return 1; } } while (0)
int main(int argc, char **argv) {
    if (argc != 4) return 2;
    const char *mode = argv[1];
    int mib = atoi(argv[2]), rounds = atoi(argv[3]), pass = 0;
    if (mib < 1 || mib > 64 || rounds < 1 || rounds > 1000) return 2;
    int device = !strcmp(mode, "device"), cpu = !strcmp(mode, "cpu");
    int once = !strcmp(mode, "once"), each = !strcmp(mode, "each");
    int back = !strcmp(mode, "both");
    if (!device && !cpu && !once && !each && !back && strcmp(mode, "first")) return 2;
    size_t n = (size_t)mib << 20;
    unsigned char *copy = malloc(n);
    if (!copy) return 2;
    void *p = NULL;
    setbuf(stdout, NULL);
    CHECK(cudaSetDevice(0));
    if (device) CHECK(cudaMalloc(&p, n));
    else CHECK(cudaMallocManaged(&p, n, cudaMemAttachGlobal));
    printf("mode=%s bytes=%zu base=%p rounds=%d\n", mode, n, p, rounds);
    if (cpu) memset(p, 0, n);
    struct cudaMemLocation gpu = {.type=cudaMemLocationTypeDevice, .id=0};
    struct cudaMemLocation host = {.type=cudaMemLocationTypeHost, .id=0};
    for (pass = 1; pass <= rounds; pass++) {
        unsigned char val = 1 + (pass - 1) % 250;
        if (each || back || (once && pass == 1)) {
            CHECK(cudaMemPrefetchAsync(p, n, gpu, 0, 0));
            CHECK(cudaDeviceSynchronize());
        }
        CHECK(cudaMemset(p, val, n));
        CHECK(cudaDeviceSynchronize());
        if (back) {
            CHECK(cudaMemPrefetchAsync(p, n, host, 0, 0));
            CHECK(cudaDeviceSynchronize());
        }
        if (device) CHECK(cudaMemcpy(copy, p, n, cudaMemcpyDeviceToHost));
        else memcpy(copy, p, n);
        for (size_t i = 0; i < n; i++) {
            if (copy[i] != val) {
                printf("pass=%d mismatch=%zu got=%u expected=%u\n", pass, i, copy[i], val);
                return 3;
            }
        }
        if (pass <= 2 || pass == rounds) printf("pass=%d verified\n", pass);
    }
    CHECK(cudaFree(p));
    free(copy);
    return 0;
}
