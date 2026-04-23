# To (maybe) Do

A collection of desires and speculations that might be useful to implement in some form.

## Semicolons

There should be an error if a line ends without a semicolon, unless it is the last, or only line in the scope. (at least in .sc files)

## arg and var

The linter can infer type and check the existence of methods if the variable is declared as a var, but not if it is declared as an argument, even if all other code is the same.

```
(
{
    var apa;

    apa = 1;
    apa.arpalsakfjladkfjaflfkj(3);
}.();

{
    arg apa;

    apa = 1;
    apa.arpalsakfjladkfjaflfkj(3);
}.();
)
```
