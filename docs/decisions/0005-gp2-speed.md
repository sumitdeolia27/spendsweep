# Why we match the speed of a gp2 disk

"gp3 is 20% cheaper than gp2" is true for each GB, but a big gp2 disk is also fast. gp3 starts at
3,000 IOPS and 125 MiB/s, and more speed costs extra. Moving a busy disk to a plain gp3 disk would
save money by making it slower, and nobody asked for that.

So EBS-002 prices a gp3 disk that is **as fast** as the gp2 disk. In Mumbai:

| gp2 disk | Plain gp3 would save | gp3 of the same speed saves |
|---|---|---|
| 100 GB | $2.28 | $2.28 |
| 200 GB | $4.56 | nothing, it costs $1.14 more |
| 500 GB | $11.40 | $5.70 |
| 2,000 GB | $45.60 | $22.80 |

That is why the 200 GB gp2 disk in `make demo` is not on the list.

**What it costs us:** we sometimes promise less than another tool does. A disk that never uses its
speed could save more, but only its owner knows that.
