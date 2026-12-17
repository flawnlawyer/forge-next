// Console/error flood: host must cap what it records.
const big = 'X'.repeat(10000);
for (let k = 0; k < 5000; k++) console.log(big + k);
for (let k = 0; k < 200; k++) setTimeout(() => { throw new Error('flood ' + k + big); }, 0);
