* Python: ParseError, missing ';'. Rust: shows s = 1 and p = 1, 2.
set i /a,b/; parameter p(i) /a 1, b 2/; scalar s /1/;
abort$(s > 50) 'big', s
s = 7;
parameter r(i)
p(i)$(ord(i) = 1) = 4;
display s, p;
